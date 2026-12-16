#!/usr/bin/env python3
"""
Unit tests for app.py (real backend) — no K8s cluster, GitHub or Gemini needed.

Covers the logic introduced/changed in the recent commits:
  • Rollout status helpers (Deployment / StatefulSet / CronJob / Job)
  • /api/services listing of CronJobs + standalone Jobs (mocked K8s API)
  • Cutoff / release-date sync from fix version, auto-lock & exception flow
  • Board carry-over when the release date is pushed past the weekly key
  • Apps-version export (board nominations + non-nominated prod)

Run:  STORAGE_BACKEND=file BOARD_DATA_DIR=/tmp/rr_unit python3 -m unittest test_app_unit -v
(The env vars are set automatically below if not provided.)
"""
import os
import sys
import json
import shutil
import tempfile
import datetime
import time
import unittest
from types import SimpleNamespace as NS
from unittest import mock

_TMP = tempfile.mkdtemp(prefix='rr_unit_')
os.environ.setdefault('STORAGE_BACKEND', 'file')
os.environ.setdefault('BOARD_DATA_DIR', _TMP)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as rr  # noqa: E402


# ── Fake K8s object builders ────────────────────────────────────────────────
def _container(image):
    return NS(image=image, readiness_probe=None, liveness_probe=None)


def fake_deployment(name='svc', replicas=2, ready=2, updated=2, available=2, unavailable=0,
                    gen=1, observed=1, conditions=None, image='reg/svc:v1.0.0', labels=None):
    return NS(
        metadata=NS(name=name, generation=gen, labels=labels or {'helm.sh/chart': 'svc-chart-1.2.3'},
                    creation_timestamp=None),
        spec=NS(replicas=replicas, template=NS(spec=NS(containers=[_container(image)]))),
        status=NS(ready_replicas=ready, updated_replicas=updated, available_replicas=available,
                  unavailable_replicas=unavailable, observed_generation=observed,
                  conditions=conditions or []),
    )


def fake_statefulset(name='sts', replicas=3, ready=3, updated=3, gen=1, observed=1):
    return NS(
        metadata=NS(name=name, generation=gen, labels={}, creation_timestamp=None),
        spec=NS(replicas=replicas, template=NS(spec=NS(containers=[_container('reg/sts:v2')]))),
        status=NS(ready_replicas=ready, updated_replicas=updated, current_replicas=ready,
                  observed_generation=observed),
    )


def fake_cronjob(name='nightly', suspend=False, schedule='0 2 * * *', active=None):
    return NS(
        metadata=NS(name=name, labels={'helm.sh/chart': 'job-0.1.0'}, creation_timestamp=None),
        spec=NS(suspend=suspend, schedule=schedule,
                job_template=NS(spec=NS(template=NS(spec=NS(containers=[_container('reg/job:v1.0.2')]))))),
        status=NS(active=active),
    )


def fake_job(name='migrate', completions=1, succeeded=1, failed=0, active=0, conditions=None,
             owner_kind=None):
    owners = [NS(kind=owner_kind)] if owner_kind else None
    return NS(
        metadata=NS(name=name, labels={}, creation_timestamp=None, owner_references=owners),
        spec=NS(completions=completions, template=NS(spec=NS(containers=[_container('reg/mig:v42')]))),
        status=NS(succeeded=succeeded, failed=failed, active=active, conditions=conditions or []),
    )


def _cond(type_, status, reason=None, message=None):
    return NS(type=type_, status=status, reason=reason, message=message)


# ════════════════════════════════════════════════════════════════════════════
class RolloutStatusTests(unittest.TestCase):
    def test_deployment_running(self):
        self.assertEqual(rr._get_deployment_rollout_status(fake_deployment())[0], 'running')

    def test_deployment_rolling(self):
        s, d = rr._get_deployment_rollout_status(fake_deployment(updated=1, ready=1, available=1))
        self.assertEqual(s, 'rolling')
        self.assertIn('1/2 updated', d)

    def test_deployment_waiting_for_controller(self):
        self.assertEqual(rr._get_deployment_rollout_status(fake_deployment(gen=3, observed=2))[0], 'rolling')

    def test_deployment_failed_progress_deadline(self):
        d = fake_deployment(updated=1, ready=1, conditions=[
            _cond('Progressing', 'False', 'ProgressDeadlineExceeded')])
        self.assertEqual(rr._get_deployment_rollout_status(d)[0], 'failed')

    def test_deployment_degraded(self):
        d = fake_deployment(ready=1, available=2, conditions=[_cond('Available', 'False', message='CrashLoop')])
        s, detail = rr._get_deployment_rollout_status(d)
        self.assertEqual(s, 'degraded')
        self.assertIn('CrashLoop', detail)

    def test_deployment_scaled_to_zero_is_not_rolling(self):
        # Regression: replicas=0 used to be coerced to 1 → reported "rolling" forever
        d = fake_deployment(replicas=0, ready=0, updated=0, available=0)
        self.assertEqual(rr._get_deployment_rollout_status(d)[0], 'scaling')

    def test_statefulset_states(self):
        self.assertEqual(rr._get_statefulset_rollout_status(fake_statefulset())[0], 'running')
        self.assertEqual(rr._get_statefulset_rollout_status(fake_statefulset(updated=1))[0], 'rolling')
        self.assertEqual(rr._get_statefulset_rollout_status(fake_statefulset(ready=2))[0], 'degraded')
        self.assertEqual(rr._get_statefulset_rollout_status(fake_statefulset(replicas=0, ready=0))[0], 'scaling')

    def test_cronjob_service(self):
        svc = rr._cronjob_to_service(fake_cronjob())
        self.assertEqual(svc['kind'], 'CronJob')
        self.assertEqual(svc['image_tag'], 'v1.0.2')
        self.assertEqual(svc['rollout_status'], 'running')
        self.assertTrue(svc['available'])
        sus = rr._cronjob_to_service(fake_cronjob(suspend=True))
        self.assertEqual(sus['rollout_status'], 'suspended')
        self.assertFalse(sus['available'])

    def test_job_service_states(self):
        self.assertEqual(rr._job_to_service(fake_job())['rollout_status'], 'running')
        self.assertEqual(rr._job_to_service(fake_job(succeeded=0, active=1))['rollout_status'], 'rolling')
        failed = fake_job(succeeded=0, failed=3, conditions=[_cond('Failed', 'True')])
        self.assertEqual(rr._job_to_service(failed)['rollout_status'], 'failed')

    def test_standalone_job_filter(self):
        self.assertTrue(rr._is_standalone_job(fake_job()))
        self.assertFalse(rr._is_standalone_job(fake_job(owner_kind='CronJob')))


# ════════════════════════════════════════════════════════════════════════════
class ListServicesTests(unittest.TestCase):
    """GET /api/services with a mocked K8s API (DEPLOY_ENV=uat path)."""

    def setUp(self):
        rr._cache.clear() if hasattr(rr, '_cache') and isinstance(rr._cache, dict) else None
        self.client = rr.app.test_client()

    def test_lists_all_workload_kinds(self):
        apps = mock.MagicMock()
        apps.list_namespaced_deployment.return_value = NS(items=[fake_deployment('api')])
        apps.list_namespaced_stateful_set.return_value = NS(items=[fake_statefulset('db')])
        apps.list_namespaced_daemon_set.return_value = NS(items=[])
        batch = mock.MagicMock()
        batch.list_namespaced_cron_job.return_value = NS(items=[fake_cronjob('nightly')])
        batch.list_namespaced_job.return_value = NS(items=[
            fake_job('migrate'), fake_job('nightly-123', owner_kind='CronJob')])
        with mock.patch.object(rr.client, 'AppsV1Api', return_value=apps), \
             mock.patch.object(rr.client, 'BatchV1Api', return_value=batch), \
             mock.patch.object(rr, '_cache_get', return_value=None), \
             mock.patch.object(rr, '_cache_set'):
            r = self.client.get('/api/services?namespace=unit-ns')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        svcs = {s['name']: s for s in r.get_json()['services']}
        self.assertEqual({svcs[n]['kind'] for n in svcs}, {'Deployment', 'StatefulSet', 'CronJob', 'Job'})
        self.assertNotIn('nightly-123', svcs, 'CronJob-owned Jobs must be filtered out')
        for s in svcs.values():
            self.assertIn('rollout_status', s, s['name'])

    def test_cronjob_api_failure_does_not_break_jobs(self):
        apps = mock.MagicMock()
        for m in ('list_namespaced_deployment', 'list_namespaced_stateful_set', 'list_namespaced_daemon_set'):
            getattr(apps, m).return_value = NS(items=[])
        batch = mock.MagicMock()
        batch.list_namespaced_cron_job.side_effect = RuntimeError('cronjobs forbidden')
        batch.list_namespaced_job.return_value = NS(items=[fake_job('migrate')])
        with mock.patch.object(rr.client, 'AppsV1Api', return_value=apps), \
             mock.patch.object(rr.client, 'BatchV1Api', return_value=batch), \
             mock.patch.object(rr, '_cache_get', return_value=None), \
             mock.patch.object(rr, '_cache_set'):
            r = self.client.get('/api/services?namespace=unit-ns2')
        names = [s['name'] for s in r.get_json()['services']]
        self.assertIn('migrate', names)


# ════════════════════════════════════════════════════════════════════════════
class CutoffAndLockTests(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        self.client = rr.app.test_client()

    # helpers
    def _board(self, **overrides):
        b = rr._new_board()
        b.update(overrides)
        rr._write_board(b)
        return b

    def test_cutoff_for_friday_matches_default(self):
        rd = rr._get_current_release_date()
        self.assertEqual(rr._get_cutoff_for_release_date(rd), rr._get_cutoff_datetime())

    def test_cutoff_is_2pm_eastern_in_winter_and_summer(self):
        # Regression: fixed CUTOFF_TZ_OFFSET=-4 made the cutoff 1 PM EST in winter.
        # Winter (EST, UTC-5): Fri 2026-11-20 → Wed 2026-11-18 14:00 EST = 19:00 UTC
        self.assertEqual(rr._get_cutoff_for_release_date('2026-11-20'), '2026-11-18T19:00:00')
        # Summer (EDT, UTC-4): Fri 2026-07-17 → Wed 2026-07-15 14:00 EDT = 18:00 UTC
        self.assertEqual(rr._get_cutoff_for_release_date('2026-07-17'), '2026-07-15T18:00:00')
        # Week after DST ends (Nov 1 2026): Fri 2026-11-06 → Wed 2026-11-04 19:00 UTC
        self.assertEqual(rr._get_cutoff_for_release_date('2026-11-06'), '2026-11-04T19:00:00')
        # Week DST starts (Mar 8 2026): Fri 2026-03-13 → Wed 2026-03-11 18:00 UTC
        self.assertEqual(rr._get_cutoff_for_release_date('2026-03-13'), '2026-03-11T18:00:00')

    def test_release_rollover_at_6pm_eastern(self):
        def at(utc_iso):
            fake = datetime.datetime.fromisoformat(utc_iso).replace(tzinfo=datetime.timezone.utc)
            return mock.patch.object(rr, '_now_local', return_value=fake.astimezone(rr._RELEASE_TZ))
        with at('2026-11-20T22:59:00'):   # Fri 5:59 PM EST → still this Friday
            self.assertEqual(rr._get_current_release_date(), '2026-11-20')
        with at('2026-11-20T23:00:00'):   # Fri 6:00 PM EST → next Friday
            self.assertEqual(rr._get_current_release_date(), '2026-11-27')
        with at('2026-11-21T01:00:00'):   # Fri 8 PM EST (already Saturday in UTC)
            self.assertEqual(rr._get_current_release_date(), '2026-11-27')

    def test_stored_old_cutoff_corrected(self):
        b = rr._new_board()
        b.update(release_date='2026-11-20', cutoff='2026-11-18T18:00:00')  # old 1 PM EST value
        rr._apply_auto_lock(b, persist=False)
        self.assertEqual(b['cutoff'], '2026-11-18T19:00:00')

    def test_release_day_over_at_6pm_eastern_not_midnight_utc(self):
        # Regression: auto-release used midnight UTC (7/8 PM ET), out of step with the 6 PM rollover
        def utcnow_at(iso):
            real = datetime.datetime
            class _DT(real):
                @classmethod
                def utcnow(cls):
                    return real.fromisoformat(iso)
            return mock.patch.object(rr.datetime, 'datetime', _DT)
        with utcnow_at('2026-11-20T22:59:00'):   # Fri 5:59 PM EST
            self.assertFalse(rr._release_day_over('2026-11-20'))
        with utcnow_at('2026-11-20T23:00:00'):   # Fri 6:00 PM EST
            self.assertTrue(rr._release_day_over('2026-11-20'))

    def test_orphaned_unreleased_board_is_archived_to_history(self):
        # Regression: a board never "Mark Released" vanished at the weekly rollover
        rr._release_history.clear()
        current_key = rr._get_current_release_date()
        prev_key = (datetime.date.fromisoformat(current_key) - datetime.timedelta(days=7)).isoformat()
        old = rr._new_board()
        old.update(release_date=prev_key, fix_version='P-OLD', status='locked',
                   services={'api': {'image_tag': 'v1', 'version_history': []}})
        rr._write_board(old, prev_key)
        cur = self.client.get('/api/release/current').get_json()     # first visit after rollover
        self.assertEqual(cur['release_date'], current_key)
        self.assertEqual(cur['services'], {})
        hist = [h for h in rr._release_history if h.get('release_date') == prev_key]
        self.assertEqual(len(hist), 1, 'previous board must be archived to history')
        self.assertEqual(hist[0]['status'], 'released')
        self.assertIn('api', hist[0]['services'])
        self.client.get('/api/release/current')                       # idempotent
        self.assertEqual(len([h for h in rr._release_history if h.get('release_date') == prev_key]), 1)

    def test_released_board_not_duplicated_in_history(self):
        rr._release_history.clear()
        current_key = rr._get_current_release_date()
        prev_key = (datetime.date.fromisoformat(current_key) - datetime.timedelta(days=7)).isoformat()
        old = rr._new_board()
        old.update(release_date=prev_key, fix_version='P-REL', status='released')
        rr._write_board(old, prev_key)
        rr._release_history.append(dict(old))                         # done by Mark Released
        self.client.get('/api/release/current')
        self.assertEqual(len(rr._release_history), 1)

    def test_parse_fix_version(self):
        self.assertEqual(rr._parse_fix_version_to_date('P26.10.01'), '2026-10-01')
        self.assertIsNone(rr._parse_fix_version_to_date('P26.13.01'))
        self.assertIsNone(rr._parse_fix_version_to_date('release-1'))

    def test_future_fix_version_cutoff_survives_get_current(self):
        # Regression: /api/release/current overwrote the synced cutoff with "this Wednesday"
        self._board()
        future = datetime.date.fromisoformat(rr._get_current_release_date()) + datetime.timedelta(days=7)
        fv = f"P{future.strftime('%y.%m.%d')}"
        r = self.client.post('/api/release/fix_version', json={'fix_version': fv})
        self.assertTrue(r.get_json().get('date_synced'))
        synced_cutoff = r.get_json()['cutoff']
        cur = self.client.get('/api/release/current').get_json()
        self.assertEqual(cur['release_date'], future.isoformat())
        self.assertEqual(cur['cutoff'], synced_cutoff)

    def test_past_fix_version_does_not_archive_board(self):
        # Regression: past release_date → board auto-released & archived immediately
        self._board(services={'api': {'image_tag': 'v1'}})
        past = datetime.date.today() - datetime.timedelta(days=3)
        r = self.client.post('/api/release/fix_version', json={'fix_version': f"P{past.strftime('%y.%m.%d')}"})
        d = r.get_json()
        self.assertIn('warning', d)
        self.assertFalse(d.get('date_synced'))
        cur = self.client.get('/api/release/current').get_json()
        self.assertNotEqual(cur['status'], 'released')
        self.assertIn('api', cur['services'])

    def test_nominate_enforces_cutoff_without_get_current(self):
        # Regression: board past cutoff but still 'open' (nobody loaded the UI)
        # accepted regular nominations.
        past_cutoff = (datetime.datetime.utcnow() - datetime.timedelta(hours=1)).isoformat()
        with mock.patch.object(rr, '_effective_cutoff', return_value=past_cutoff):
            self._board(status='open')
            r = self.client.post('/api/release/nominate',
                                 json={'service_name': 'etl-transformer', 'is_custom': True,
                                       'manual_version': '1.0', 'nominated_by': 'unit'})
        self.assertEqual(r.status_code, 403)
        self.assertTrue(r.get_json().get('is_locked'))
        self.assertEqual(rr._read_board()['status'], 'locked')

    def test_exception_flow_after_unlock(self):
        past_cutoff = (datetime.datetime.utcnow() - datetime.timedelta(hours=1)).isoformat()
        with mock.patch.object(rr, '_effective_cutoff', return_value=past_cutoff):
            self._board(status='locked', auto_locked=True)
            self.assertEqual(self.client.post('/api/release/unlock', json={}).status_code, 200)
            cur = self.client.get('/api/release/current').get_json()
            self.assertEqual(cur['status'], 'open', 'manual unlock must not be re-locked')
            self.assertTrue(cur['manually_unlocked'])
            body = {'service_name': 'etl-transformer', 'is_custom': True, 'manual_version': '1.0'}
            r = self.client.post('/api/release/nominate', json=body)
            self.assertEqual(r.status_code, 403)
            self.assertTrue(r.get_json().get('exception_required'))
            r = self.client.post('/api/release/nominate', json=dict(body, is_exception=True))
            self.assertEqual(r.status_code, 400)
            r = self.client.post('/api/release/nominate', json=dict(
                body, is_exception=True, exception_reason='hotfix', exception_approver='vp'))
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))

    def test_unlock_before_cutoff_does_not_suppress_auto_lock(self):
        future_cutoff = (datetime.datetime.utcnow() + datetime.timedelta(hours=1)).isoformat()
        past_cutoff = (datetime.datetime.utcnow() - datetime.timedelta(hours=1)).isoformat()
        with mock.patch.object(rr, '_effective_cutoff', return_value=future_cutoff):
            self._board(status='locked')                      # manual lock (finalize)
            self.client.post('/api/release/unlock', json={})  # unlock before cutoff
            self.client.get('/api/release/current')           # clears manual_unlock
        with mock.patch.object(rr, '_effective_cutoff', return_value=past_cutoff):
            cur = self.client.get('/api/release/current').get_json()
        self.assertEqual(cur['status'], 'locked')

    def test_manual_lock_never_auto_unlocked(self):
        # Pin the cutoff in the future so the board starts 'open' at any time of day
        future = (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat()
        with mock.patch.object(rr, '_effective_cutoff', return_value=future):
            self.client.get('/api/release/current')
            self.assertEqual(self.client.post('/api/release/finalize', json={}).status_code, 200)
            cur = self.client.get('/api/release/current').get_json()
        self.assertEqual(cur['status'], 'locked')
        self.assertFalse(cur.get('auto_locked'))

    def test_board_carry_over_when_release_pushed_past_week(self):
        current_key = rr._get_current_release_date()
        prev_key = (datetime.date.fromisoformat(current_key) - datetime.timedelta(days=7)).isoformat()
        b = rr._new_board()
        b.update(release_date=current_key, services={'api': {'image_tag': 'v9'}})
        rr._write_board(b, prev_key)  # stored under last week's key, release moved to this week
        loaded = rr._read_board()
        self.assertIsNotNone(loaded)
        self.assertIn('api', loaded['services'])
        self.assertTrue(os.path.exists(rr._board_file_path(current_key)))


# ════════════════════════════════════════════════════════════════════════════
def _api_404():
    return rr.client.exceptions.ApiException(status=404, reason='Not Found')


def _k8s_mocks(found_kind=None, obj=None, error=None):
    """MagicMock AppsV1Api/BatchV1Api where only `found_kind` exists."""
    apps, batch = mock.MagicMock(), mock.MagicMock()
    readers = {
        'Deployment': (apps, 'read_namespaced_deployment'),
        'StatefulSet': (apps, 'read_namespaced_stateful_set'),
        'DaemonSet': (apps, 'read_namespaced_daemon_set'),
        'CronJob': (batch, 'read_namespaced_cron_job'),
        'Job': (batch, 'read_namespaced_job'),
    }
    for kind, (api, meth) in readers.items():
        if error is not None:
            getattr(api, meth).side_effect = error
        elif kind == found_kind:
            getattr(api, meth).side_effect = obj if callable(obj) else (lambda *a, **k: obj)
        else:
            getattr(api, meth).side_effect = _api_404()
    return (mock.patch.object(rr.client, 'AppsV1Api', return_value=apps),
            mock.patch.object(rr.client, 'BatchV1Api', return_value=batch))


class NominationTests(unittest.TestCase):
    FUTURE = (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat()

    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        self.client = rr.app.test_client()
        self._cut = mock.patch.object(rr, '_effective_cutoff', return_value=self.FUTURE)
        self._cut.start()
        rr._write_board(rr._new_board())

    def tearDown(self):
        self._cut.stop()

    def _nominate(self, name, **extra):
        return self.client.post('/api/release/nominate',
                                json=dict({'service_name': name, 'nominated_by': 'unit'}, **extra))

    def test_k8s_service_version_resolved(self):
        p1, p2 = _k8s_mocks('Deployment', fake_deployment('api', image='reg/api:v2.4.1'))
        with p1, p2:
            r = self._nominate('api')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        svc = rr._read_board()['services']['api']
        self.assertEqual((svc['image_tag'], svc['kind'], svc['helm_version']),
                         ('v2.4.1', 'Deployment', 'svc-chart-1.2.3'))

    def test_daemonset_can_be_nominated(self):
        # Regression: DaemonSets are listed on the Board tab but were nominated with an EMPTY version
        ds = fake_deployment('log-agent', image='reg/fluentbit:3.1.0')
        p1, p2 = _k8s_mocks('DaemonSet', ds)
        with p1, p2:
            r = self._nominate('log-agent')
        self.assertEqual(r.status_code, 200)
        svc = rr._read_board()['services']['log-agent']
        self.assertEqual((svc['image_tag'], svc['kind']), ('3.1.0', 'DaemonSet'))

    def test_unknown_service_rejected_not_saved_empty(self):
        p1, p2 = _k8s_mocks(None)
        with p1, p2:
            r = self._nominate('typo-servce')
        self.assertEqual(r.status_code, 404)
        self.assertNotIn('typo-servce', rr._read_board()['services'])

    def test_cluster_unreachable_does_not_wipe_existing_version(self):
        # Regression: a K8s error during RE-nomination overwrote a good tag with ''
        p1, p2 = _k8s_mocks('Deployment', fake_deployment('api', image='reg/api:v2.4.1'))
        with p1, p2:
            self._nominate('api')
        p1, p2 = _k8s_mocks(error=ConnectionError('Max retries exceeded'))
        with p1, p2:
            r = self._nominate('api', notes='retry')
        self.assertEqual(r.status_code, 424)
        self.assertEqual(rr._read_board()['services']['api']['image_tag'], 'v2.4.1')

    def test_custom_component_requires_version(self):
        r = self._nominate('etl-transformer', is_custom=True)
        self.assertEqual(r.status_code, 400)
        r = self._nominate('etl-transformer', is_custom=True, manual_version='1.4.0')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(rr._read_board()['services']['etl-transformer']['image_tag'], '1.4.0')

    def test_same_version_renomination_does_not_add_history(self):
        self._nominate('etl-transformer', is_custom=True, manual_version='1.4.0')
        self._nominate('etl-transformer', is_custom=True, manual_version='1.4.0', notes='new notes')
        svc = rr._read_board()['services']['etl-transformer']
        self.assertEqual(len(svc['version_history']), 1)
        self.assertEqual(svc['notes'], 'new notes')
        self._nominate('etl-transformer', is_custom=True, manual_version='1.5.0')
        self.assertEqual(len(rr._read_board()['services']['etl-transformer']['version_history']), 2)

    def test_legacy_record_without_version_history(self):
        b = rr._read_board()
        b['services']['old-svc'] = {'name': 'old-svc', 'image_tag': '0.9', 'is_custom': True}
        rr._write_board(b)
        r = self._nominate('old-svc', is_custom=True, manual_version='1.0')
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(rr._read_board()['services']['old-svc']['version_history'][-1]['to_tag'], '1.0')

    def test_concurrent_nomination_not_lost(self):
        # Regression: nominate read the board, did slow K8s I/O, then wrote back a STALE
        # copy — wiping any nomination made by someone else in the meantime.
        def slow_lookup(*a, **k):
            b = rr._read_board()  # someone else nominates while we wait on K8s
            b['services']['other-svc'] = {'name': 'other-svc', 'image_tag': '7.0', 'version_history': []}
            rr._write_board(b)
            return fake_deployment('api', image='reg/api:v2.4.1')
        p1, p2 = _k8s_mocks('Deployment', slow_lookup)
        with p1, p2:
            r = self._nominate('api')
        self.assertEqual(r.status_code, 200)
        services = rr._read_board()['services']
        self.assertIn('api', services)
        self.assertIn('other-svc', services, 'concurrent nomination was overwritten')

    def test_rollback_only_to_previous_versions(self):
        self._nominate('etl-transformer', is_custom=True, manual_version='1.4.0')
        self._nominate('etl-transformer', is_custom=True, manual_version='1.5.0')
        r = self.client.post('/api/release/rollback', json={'service_name': 'etl-transformer',
                                                            'target_tag': '9.9.9'})
        self.assertEqual(r.status_code, 400)
        r = self.client.post('/api/release/rollback', json={'service_name': 'etl-transformer',
                                                            'target_tag': '1.4.0'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(rr._read_board()['services']['etl-transformer']['image_tag'], '1.4.0')

    def test_rollback_keeps_registry_port(self):
        b = rr._read_board()
        b['services']['api'] = {'name': 'api', 'image': 'registry:5000/team/api:v2', 'image_tag': 'v2',
                                'version_history': [{'from_tag': 'v1', 'to_tag': 'v2'}]}
        rr._write_board(b)
        self.client.post('/api/release/rollback', json={'service_name': 'api', 'target_tag': 'v1'})
        self.assertEqual(rr._read_board()['services']['api']['image'], 'registry:5000/team/api:v1')

    def test_remove_and_rollback_blocked_on_stale_open_board_past_cutoff(self):
        self._nominate('etl-transformer', is_custom=True, manual_version='1.4.0')
        past = (datetime.datetime.utcnow() - datetime.timedelta(hours=1)).isoformat()
        with mock.patch.object(rr, '_effective_cutoff', return_value=past):
            r = self.client.delete('/api/release/remove', json={'service_name': 'etl-transformer'})
        self.assertEqual(r.status_code, 403)
        self.assertIn('etl-transformer', rr._read_board()['services'])


# ════════════════════════════════════════════════════════════════════════════
class _FakeResp:
    def __init__(self, status, data=None, text=''):
        self.status_code = status
        self._data = data
        self.text = text or json.dumps(data or {})
        self.headers = {'content-type': 'application/json'}

    def json(self):
        return self._data


class FakeGitHub:
    """Tiny in-memory GitHub: branches (name→sha), files (branch→text), PRs."""

    def __init__(self, branches=('main', 'uat', 'e2e'), files=None):
        import requests as _rq
        self._rq = _rq
        self.branches = {b: f'sha-{b}' for b in branches}
        self.files = dict(files or {})
        self.prs = []
        self.calls = []

    def _http_error(self, status):
        resp = _FakeResp(status, {'message': 'Not Found'})
        return self._rq.exceptions.HTTPError(response=resp)

    # _github_get(path, params)
    def get_json(self, path, params=None):
        self.calls.append(('GET', path, params))
        if path == '/repos/org/deploy':
            return {'default_branch': 'main'}
        if '/git/ref/heads/' in path:
            br = path.split('/git/ref/heads/', 1)[1]
            if br not in self.branches:
                raise self._http_error(404)
            return {'object': {'sha': self.branches[br]}}
        if path.endswith('/pulls'):
            head = (params or {}).get('head', '').split(':', 1)[-1]
            return [p for p in self.prs if p['head'] == head and p['state'] == 'open']
        raise self._http_error(404)

    # _github_post(path, data)
    def post(self, path, data=None):
        self.calls.append(('POST', path, data))
        if path.endswith('/git/refs'):
            self.branches[data['ref'].replace('refs/heads/', '')] = data['sha']
            return _FakeResp(201, {})
        if path.endswith('/pulls'):
            if self.files.get(data['head']) == self.files.get(data['base']):
                return _FakeResp(422, {}, 'No commits between uat and head')
            pr = {'number': 100 + len(self.prs), 'html_url': f'https://gh/pr/{100 + len(self.prs)}',
                  'head': data['head'], 'base': data['base'], 'state': 'open'}
            self.prs.append(pr)
            return _FakeResp(201, pr)
        return _FakeResp(404, {})

    # gh_http.get / put / patch
    def http_get(self, url, params=None, headers=None, timeout=None):
        br = (params or {}).get('ref')
        if br in self.files:
            import base64 as b64
            return _FakeResp(200, {'sha': f'f-{br}', 'content': b64.b64encode(self.files[br].encode()).decode()})
        return _FakeResp(404, {})

    def http_put(self, url, headers=None, json=None, timeout=None):
        import base64 as b64
        self.calls.append(('PUT', json['branch']))
        self.files[json['branch']] = b64.b64decode(json['content']).decode()
        return _FakeResp(201, {'commit': {'html_url': f'https://gh/commit/{json["branch"]}'}})

    def http_patch(self, url, headers=None, json=None, timeout=None):
        br = url.split('/git/refs/heads/', 1)[1]
        self.calls.append(('PATCH', br, json))
        self.branches[br] = json['sha']
        return _FakeResp(200, {})

    def patches(self):
        http = mock.MagicMock()
        http.get.side_effect = self.http_get
        http.put.side_effect = self.http_put
        http.patch.side_effect = self.http_patch
        return [mock.patch.object(rr, '_github_get', side_effect=self.get_json),
                mock.patch.object(rr, '_github_post', side_effect=self.post),
                mock.patch.object(rr, 'gh_http', http),
                mock.patch.object(rr, 'get_gh_token', return_value='tok'),
                mock.patch.object(rr, 'QA_DEPLOY_REPO', 'org/deploy')]


class VersionYamlTests(unittest.TestCase):
    PROD = [
        {'name': 'billing-service', 'image': 'reg.example.com/team/billing:v2.3.3',
         'image_tag': 'v2.3.3', 'helm_version': 'billing-chart-0.5.0', 'kind': 'Deployment'},
        {'name': 'auth-service', 'image': 'reg:5000/auth@sha256:abc', 'image_tag': 'v2.7.0',
         'helm_version': 'auth-chart-0.8.0', 'kind': 'Deployment'},
        {'name': 'billing-worker', 'image': 'reg.example.com/team/billing:v2.3.3',
         'image_tag': 'v2.3.3', 'helm_version': 'billing-chart-0.5.0', 'kind': 'Deployment'},
    ]

    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        self.client = rr.app.test_client()
        rr._qa_state.clear()
        rr._qa_state.update({'status': 'idle'})
        b = rr._new_board()
        b['services'] = {
            'billing-service': {'image': 'reg.example.com/team/billing:v2.4.1', 'image_tag': 'v2.4.1',
                                'helm_version': 'billing-chart-0.6.0', 'kind': 'Deployment'},
            'spark-etl': {'is_custom': True, 'image_tag': '1.0'},
        }
        rr._write_board(b)

    def test_image_app_name(self):
        self.assertEqual(rr._image_app_name('reg.example.com/team/billing:v2.3.3'), 'billing')
        self.assertEqual(rr._image_app_name('reg:5000/auth@sha256:abc'), 'auth')
        self.assertEqual(rr._image_app_name('nginx'), 'nginx')
        self.assertEqual(rr._image_app_name('', 'fallback-svc'), 'fallback-svc')

    def test_manifest_keyed_by_image_board_wins(self):
        apps, details, conflicts = rr._build_apps_manifest(rr._read_board(), self.PROD)
        self.assertEqual(set(apps), {'billing', 'auth'})          # worker shares billing image
        self.assertEqual(apps['billing'], {'image_version': 'v2.4.1', 'helm_version': '0.6.0'})
        self.assertEqual(details['billing']['source'], 'board')
        self.assertEqual(apps['auth'], {'image_version': 'v2.7.0', 'helm_version': '0.8.0'})
        self.assertEqual(conflicts, [])

    def test_conflict_reported_for_same_image_different_versions(self):
        prod = self.PROD + [{'name': 'auth-admin', 'image': 'reg/auth:v9', 'image_tag': 'v9',
                             'helm_version': 'auth-chart-0.9.0'}]
        apps, _, conflicts = rr._build_apps_manifest({'services': {}}, prod)
        self.assertEqual(apps['auth']['image_version'], 'v2.7.0')  # first one kept
        self.assertEqual(len(conflicts), 1)

    def test_yaml_format_is_minimal(self):
        import yaml
        text = rr._format_apps_yaml({'billing': {'image_version': 'v2.4.1', 'helm_version': '0.6.0'}})
        self.assertEqual(text, 'apps:\n  billing:\n    image_version: "v2.4.1"\n    helm_version: "0.6.0"\n')
        self.assertEqual(yaml.safe_load(text), {'apps': {'billing': {'image_version': 'v2.4.1',
                                                                     'helm_version': '0.6.0'}}})

    def test_normalize_legacy_and_new(self):
        legacy = {'services': {'billing-service': {'image': 'r/billing:v1', 'image_tag': 'v1',
                                                   'helm_version': 'billing-chart-0.5.0'}}}
        self.assertEqual(rr._normalize_version_doc(legacy),
                         {'billing': {'image_version': 'v1', 'helm_version': '0.5.0'}})
        new = {'apps': {'billing': {'image_version': 'v1', 'helm_version': '0.5.0'}}}
        self.assertEqual(rr._normalize_version_doc(new), legacy and
                         {'billing': {'image_version': 'v1', 'helm_version': '0.5.0'}})

    def test_download_fresh_and_prod_unavailable(self):
        with mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=(self.PROD, None)):
            r = self.client.get('/api/qa/version-yaml')
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers['X-Version-Source'], 'fresh')
        self.assertIn('attachment; filename=version-', r.headers['Content-Disposition'])
        self.assertTrue(r.get_data(as_text=True).startswith('apps:\n'))
        with mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=([], 'Production cluster is not reachable: test')):
            self.assertEqual(self.client.get('/api/qa/version-yaml').status_code, 424)
        self.assertEqual(self.client.get('/api/qa/version-yaml?source=pushed').status_code, 404)

    # ── UAT PR helper ──
    def _run_pr(self, gh, content='apps:\n  billing: {}\n'):
        ps = gh.patches()
        for p in ps:
            p.start()
        try:
            return rr._create_or_update_uat_pr(content, '2026-11-20', 'qa-user')
        finally:
            for p in ps:
                p.stop()

    def test_pr_created_from_uat(self):
        gh = FakeGitHub(files={'uat': 'apps: {}\n'})
        res = self._run_pr(gh)
        self.assertEqual(res['status'], 'created', res)
        self.assertEqual(res['branch'], 'release-readiness/uat-2026-11-20')
        self.assertEqual(gh.branches[res['branch']], 'sha-uat', 'head branch must start from uat')
        self.assertEqual(gh.prs[0]['base'], 'uat')
        self.assertEqual(gh.files[res['branch']], 'apps:\n  billing: {}\n')

    def test_pr_updated_when_already_open(self):
        gh = FakeGitHub(files={'uat': 'old\n'})
        first = self._run_pr(gh)
        second = self._run_pr(gh, content='apps:\n  billing: {v: 2}\n')
        self.assertEqual(second['status'], 'updated')
        self.assertEqual(second['pr_number'], first['pr_number'])
        self.assertEqual(len(gh.prs), 1)

    def test_pr_skipped_when_uat_identical(self):
        gh = FakeGitHub(files={'uat': 'apps:\n  billing: {}\n'})
        self.assertEqual(self._run_pr(gh)['status'], 'up_to_date')
        self.assertEqual(gh.prs, [])

    def test_pr_stale_head_branch_reset_to_uat(self):
        gh = FakeGitHub(branches=('main', 'uat', 'e2e', 'release-readiness/uat-2026-11-20'),
                        files={'uat': 'old\n'})
        gh.branches['release-readiness/uat-2026-11-20'] = 'sha-stale'
        self._run_pr(gh)
        self.assertIn(('PATCH', 'release-readiness/uat-2026-11-20', {'sha': 'sha-uat', 'force': True}), gh.calls)

    def test_pr_error_when_uat_branch_missing(self):
        gh = FakeGitHub(branches=('main', 'e2e'))
        self.assertIn('does not exist', self._run_pr(gh)['error'])

    # ── Full prepare flow (background greenlet run inline) ──
    def test_prepare_pushes_e2e_and_opens_uat_pr(self):
        gh = FakeGitHub(files={'uat': 'apps: {}\n'})
        past = (datetime.datetime.utcnow() - datetime.timedelta(hours=1)).isoformat()
        import gevent
        ps = gh.patches() + [
            mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=(self.PROD, None)),
            mock.patch.object(rr, 'is_gh_authenticated', return_value=True),
            mock.patch.object(rr, '_effective_cutoff', return_value=past),
            mock.patch.object(gevent, 'spawn', side_effect=lambda fn, *a, **k: fn(*a, **k)),
        ]
        for p in ps:
            p.start()
        try:
            r = self.client.post('/api/qa/prepare')
            self.assertEqual(r.status_code, 202, r.get_data(as_text=True))
            st = self.client.get('/api/qa/prepare/status').get_json()
            dl = self.client.get('/api/qa/version-yaml')
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(st['status'], 'e2e_pushed')
        self.assertEqual(st['uat_pr_status'], 'created')
        self.assertTrue(st['uat_pr_url'])
        self.assertEqual({a['app'] for a in st['apps']}, {'billing', 'auth'})
        self.assertEqual(gh.files['e2e'], gh.files['release-readiness/uat-' + rr._read_board()['release_date']])
        self.assertEqual(dl.headers['X-Version-Source'], 'pushed')
        self.assertEqual(dl.get_data(as_text=True), gh.files['e2e'])

    def test_drift_check_reads_new_format(self):
        e2e = {'apps': {'billing': {'image_version': 'v2.4.0', 'helm_version': '0.6.0'},
                        'auth': {'image_version': 'v2.7.0', 'helm_version': '0.8.0'}}}
        with mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=(self.PROD, None)), \
             mock.patch.object(rr, 'is_gh_authenticated', return_value=True), \
             mock.patch.object(rr, '_fetch_version_yaml_from_branch', return_value=e2e):
            d = self.client.post('/api/qa/drift-check').get_json()
        self.assertEqual(d['status'], 'drift')
        self.assertEqual([x['service'] for x in d['drifts']], ['billing'])
        self.assertEqual((d['drifts'][0]['e2e_tag'], d['drifts'][0]['current_tag']), ('v2.4.0', 'v2.4.1'))


# ════════════════════════════════════════════════════════════════════════════
class SharedQAStateTests(unittest.TestCase):
    """QA state must be shared by both gunicorn workers (file-backed)."""

    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        rr._qa_state.reset()
        self.client = rr.app.test_client()

    def test_state_visible_to_another_worker(self):
        worker_b = rr._SharedQAState(rr._QA_STATE_DEFAULTS)  # separate in-memory copy
        self.assertEqual(worker_b.get('status'), 'idle')
        rr._qa_state.update({'status': 'e2e_pushed', 'uat_pr_url': 'https://gh/pr/7'})
        self.assertEqual(worker_b.get('status'), 'e2e_pushed')
        self.assertEqual(worker_b['uat_pr_url'], 'https://gh/pr/7')
        worker_b['prod_status'] = 'pushed'                     # B writes, A sees it
        self.assertEqual(rr._qa_state.get('prod_status'), 'pushed')
        self.assertEqual(rr._qa_state.get('uat_pr_url'), 'https://gh/pr/7', 'B must not clobber A')

    def test_only_one_prepare_at_a_time_across_workers(self):
        self.assertTrue(rr._qa_try_start_prepare('2026-11-20', 'pending'))
        self.assertFalse(rr._qa_try_start_prepare('2026-11-20', 'pending'))
        self.assertTrue(rr._qa_prepare_in_progress())

    def test_stale_preparing_is_not_stuck_forever(self):
        old = (datetime.datetime.utcnow() - datetime.timedelta(minutes=30)).isoformat()
        rr._qa_state.update({'status': 'preparing', 'preparing_started_at': old})
        self.assertFalse(rr._qa_prepare_in_progress())
        self.assertTrue(rr._qa_try_start_prepare('2026-11-20', 'pending'))
        rr._qa_state.update({'status': 'preparing', 'preparing_started_at': old})
        rr._write_board(rr._new_board())
        st = self.client.get('/api/qa/prepare/status').get_json()
        self.assertEqual(st['status'], 'error')
        self.assertIn('did not finish', st['error'])

    def test_state_reset_when_release_changes(self):
        b = rr._new_board()
        rr._write_board(b)
        rr._qa_state.update({'status': 'e2e_pushed', 'release_date': '2020-01-03',
                             'uat_pr_url': 'https://gh/pr/old'})
        st = self.client.get('/api/qa/prepare/status').get_json()
        self.assertEqual(st['status'], 'idle')
        self.assertIsNone(st['uat_pr_url'])
        self.assertEqual(rr._qa_state.get('release_date'), b['release_date'])

    def test_prod_push_uses_apps_format_nominated_only(self):
        import yaml
        b = rr._new_board()
        b['services'] = {
            'billing-service': {'image': 'reg/team/billing:v2.4.1', 'image_tag': 'v2.4.1',
                                'helm_version': 'billing-chart-0.6.0'},
            'spark-etl': {'is_custom': True, 'image_tag': '1.0'},
        }
        rr._write_board(b)
        gh = FakeGitHub()
        ps = gh.patches() + [mock.patch.object(rr, 'is_gh_authenticated', return_value=True),
                             mock.patch.object(rr, '_fetch_prod_services_or_error',
                                               side_effect=AssertionError('prod must not be read'))]
        for p in ps:
            p.start()
        try:
            r = self.client.post('/api/qa/prepare-prod', json={'change_ticket': 'CHG0012345'})
            dl = self.client.get('/api/qa/version-yaml?target=prod')
        finally:
            for p in ps:
                p.stop()
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        expected = {'apps': {'billing': {'image_version': 'v2.4.1', 'helm_version': '0.6.0'}}}
        self.assertEqual(yaml.safe_load(gh.files['prod']), expected)
        self.assertEqual(gh.files['prod'], gh.files['preprod'])
        self.assertNotIn('change_ticket', gh.files['prod'])
        self.assertEqual(r.get_json()['total'], 1)
        self.assertEqual(dl.headers['X-Version-Source'], 'pushed')
        self.assertEqual(dl.get_data(as_text=True), gh.files['prod'])
        self.assertIn('-prod-', dl.headers['Content-Disposition'])
        audit = rr._read_board()['audit_trail'][-1]
        self.assertEqual((audit['action'], audit['change_ticket']), ('qa_prod_prepared', 'CHG0012345'))


# ════════════════════════════════════════════════════════════════════════════
class PreprodTests(unittest.TestCase):
    ENV_KEYS = ('PREPROD_CLUSTER_API', 'PREPROD_CLUSTER_TOKEN', 'PREPROD_NAMESPACE',
                'PREPROD_CLUSTER_VERIFY_SSL', 'PROD_CLUSTER_API', 'PROD_CLUSTER_TOKEN', 'PROD_NAMESPACE')
    SVCS = [{'name': 'billing-service', 'kind': 'Deployment', 'image': 'r/billing:v2.4.1',
             'image_tag': 'v2.4.1', 'helm_version': 'billing-chart-0.6.0'}]

    def setUp(self):
        self.client = rr.app.test_client()
        rr._cache.clear()
        self._env = mock.patch.dict(os.environ, {k: '' for k in self.ENV_KEYS})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        rr._cache.clear()

    def test_not_configured_message(self):
        d = self.client.get('/api/preprod/services').get_json()
        self.assertFalse(d['connected'])
        self.assertIn('PREPROD_NAMESPACE', d['error'])

    def test_same_namespace_as_prod_rejected(self):
        os.environ.update({'PREPROD_NAMESPACE': 'prod-ns', 'PROD_NAMESPACE': 'prod-ns'})
        d = self.client.get('/api/preprod/services').get_json()
        self.assertFalse(d['connected'])
        self.assertIn('same as the Prod namespace', d['error'])

    def test_prod_credentials_missing_explained(self):
        os.environ['PREPROD_NAMESPACE'] = 'preprod'
        d = self.client.get('/api/preprod/services').get_json()
        self.assertFalse(d['connected'])
        self.assertIn('production cluster connection', d['error'])
        self.assertIn('PROD_CLUSTER_TOKEN', d['error'])

    def test_forbidden_namespace_gives_rbac_hint(self):
        os.environ['PREPROD_NAMESPACE'] = 'preprod'
        apps = mock.MagicMock()
        apps.list_namespaced_deployment.side_effect = rr.client.exceptions.ApiException(status=403, reason='Forbidden')
        with mock.patch.object(rr, '_get_prod_api_client', return_value=(object(), None)), \
             mock.patch.object(rr.client, 'AppsV1Api', return_value=apps):
            d = self.client.get('/api/preprod/services').get_json()
        self.assertFalse(d['connected'])
        self.assertIn('403', d['error'])
        self.assertIn('preprod-viewer-rolebinding.yaml', d['error'])

    def test_prod_client_sends_bearer_via_default_headers(self):
        os.environ.update({'PROD_CLUSTER_API': 'https://api.prod:6443', 'PROD_CLUSTER_TOKEN': 'ptok'})
        c, err = rr._get_prod_api_client()
        self.assertIsNone(err)
        self.assertEqual(c.default_headers.get('Authorization'), 'Bearer ptok')
        self.assertFalse(c.configuration.api_key, 'api_key auth is broken under gevent — must not be used')

    def test_separate_cluster_lists_services_with_bearer_header(self):
        os.environ.update({'PREPROD_CLUSTER_API': 'https://api.preprod:6443', 'PREPROD_CLUSTER_TOKEN': 'tok123',
                           'PREPROD_NAMESPACE': 'pp-ns', 'PREPROD_CLUSTER_VERIFY_SSL': 'false'})
        seen = {}

        def fake_list(api_client, ns, prefix):
            seen.update(ns=ns, auth=api_client.default_headers.get('Authorization'),
                        host=api_client.configuration.host, verify=api_client.configuration.verify_ssl)
            return self.SVCS
        with mock.patch.object(rr, '_list_services_from_api', side_effect=fake_list), \
             mock.patch.object(rr.client, 'AppsV1Api', return_value=mock.MagicMock()):
            d = self.client.get('/api/preprod/services').get_json()
        self.assertTrue(d['connected'])
        self.assertEqual(d['namespace'], 'pp-ns')
        self.assertEqual(d['services'], self.SVCS)
        self.assertEqual(seen, {'ns': 'pp-ns', 'auth': 'Bearer tok123',
                                'host': 'https://api.preprod:6443', 'verify': False})

    def test_namespace_on_prod_cluster_reuses_prod_connection(self):
        os.environ['PREPROD_NAMESPACE'] = 'preprod'
        prod_client = object()
        with mock.patch.object(rr, '_get_prod_api_client', return_value=(prod_client, None)) as gp, \
             mock.patch.object(rr, '_list_services_from_api', return_value=self.SVCS) as ls, \
             mock.patch.object(rr.client, 'AppsV1Api', return_value=mock.MagicMock()):
            d = self.client.get('/api/preprod/services').get_json()
        self.assertTrue(d['connected'])
        gp.assert_called_once()
        self.assertIs(ls.call_args[0][0], prod_client)
        self.assertEqual(ls.call_args[0][1], 'preprod')

    def test_cluster_error_reported_not_raised(self):
        os.environ['PREPROD_NAMESPACE'] = 'preprod'
        with mock.patch.object(rr, '_get_prod_api_client', return_value=(object(), None)), \
             mock.patch.object(rr.client, 'AppsV1Api', return_value=mock.MagicMock()), \
             mock.patch.object(rr, '_list_services_from_api', side_effect=ConnectionError('unreachable')):
            r = self.client.get('/api/preprod/services')
        self.assertEqual(r.status_code, 200)
        self.assertFalse(r.get_json()['connected'])
        self.assertIn('unreachable', r.get_json()['error'])


# ════════════════════════════════════════════════════════════════════════════
class ProdUnreachableTests(unittest.TestCase):
    """UAT deployment without network access to the prod cluster must never crash or
    hang — every version.yaml generator / env tab returns a fast, clear message."""

    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        rr._cache.clear()
        rr._unreachable_clusters.clear()
        rr._qa_state.reset()
        self.client = rr.app.test_client()
        b = rr._new_board()
        b['services'] = {'billing-service': {'image': 'r/billing:v2.4.1', 'image_tag': 'v2.4.1',
                                             'helm_version': 'billing-chart-0.6.0'}}
        rr._write_board(b)
        self._env = mock.patch.dict(os.environ, {
            'PROD_CLUSTER_API': 'https://api.prod.example:6443', 'PROD_CLUSTER_TOKEN': 'tok',
            'PROD_NAMESPACE': 'prod-ns', 'PREPROD_NAMESPACE': 'preprod-ns', 'PREPROD_CLUSTER_API': ''})
        self._env.start()
        self.calls = 0

        def blocked(*a, **k):  # what urllib3 raises when a firewall drops packets
            self.calls += 1
            raise Exception("HTTPSConnectionPool(host='api.prod.example', port=6443): "
                            "Max retries exceeded (Caused by ConnectTimeoutError(... 'Connection to "
                            "api.prod.example timed out. (connect timeout=4.0)'))")
        apps = mock.MagicMock()
        for m in ('list_namespaced_deployment', 'list_namespaced_stateful_set', 'list_namespaced_daemon_set'):
            getattr(apps, m).side_effect = blocked
        batch = mock.MagicMock()
        batch.list_namespaced_cron_job.side_effect = blocked
        batch.list_namespaced_job.side_effect = blocked
        self._p = [mock.patch.object(rr.client, 'AppsV1Api', return_value=apps),
                   mock.patch.object(rr.client, 'BatchV1Api', return_value=batch),
                   mock.patch.object(rr, 'is_gh_authenticated', return_value=True)]
        for p in self._p:
            p.start()

    def tearDown(self):
        for p in self._p:
            p.stop()
        self._env.stop()
        rr._unreachable_clusters.clear()
        rr._cache.clear()

    def _assert_clear_message(self, r):
        self.assertEqual(r.status_code, 424, r.get_data(as_text=True)[:300])
        d = r.get_json()
        self.assertTrue(d['prod_unavailable'])
        self.assertIn('not reachable', d['error'])
        self.assertIn('timed out', d['error'])
        self.assertIn('no partial file', d['error'])

    def test_export_apps_versions(self):
        self._assert_clear_message(self.client.get('/api/release/export/apps'))

    def test_qa_download_e2e(self):
        self._assert_clear_message(self.client.get('/api/qa/version-yaml'))

    def test_qa_prepare(self):
        past = (datetime.datetime.utcnow() - datetime.timedelta(hours=1)).isoformat()
        with mock.patch.object(rr, '_effective_cutoff', return_value=past), \
             mock.patch.object(rr, 'QA_DEPLOY_REPO', 'org/deploy'):
            self._assert_clear_message(self.client.post('/api/qa/prepare'))
        self.assertNotEqual(rr._qa_state.get('status'), 'preparing', 'must not leave a stuck job')

    def test_qa_drift_check(self):
        self._assert_clear_message(self.client.post('/api/qa/drift-check'))

    def test_prod_only_download_still_works(self):
        # Nominated-only prod file needs no prod access
        r = self.client.get('/api/qa/version-yaml?target=prod')
        self.assertEqual(r.status_code, 200)
        self.assertIn('billing', r.get_data(as_text=True))

    def test_fail_fast_one_probe_then_cached(self):
        self.client.get('/api/release/export/apps')
        self.assertEqual(self.calls, 1, 'should stop after ONE failed probe, not try all 5 workload kinds')
        r = self.client.get('/api/qa/version-yaml')       # second click: cached, no network call
        self.assertEqual(self.calls, 1)
        self.assertIn('last checked', r.get_json()['error'])

    def test_prod_and_preprod_tabs_report_not_crash(self):
        d = self.client.get('/api/prod/services').get_json()
        self.assertFalse(d['connected'])
        self.assertIn('timed out', d['error'])
        d = self.client.get('/api/preprod/services').get_json()
        self.assertFalse(d['connected'])
        self.assertIn('timed out', d['error'])

    def test_not_configured_is_immediate(self):
        os.environ['PROD_CLUSTER_API'] = ''
        r = self.client.get('/api/release/export/apps')
        self.assertEqual(r.status_code, 424)
        self.assertIn('not configured', r.get_json()['error'])
        self.assertEqual(self.calls, 0)

    def test_timeouts_are_short(self):
        self.assertLessEqual(rr._REMOTE_TIMEOUT[0], 5)   # connect timeout


# ════════════════════════════════════════════════════════════════════════════
def _make_jwt(payload):
    import base64 as b64
    enc = lambda d: b64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip('=')
    return f"{enc({'alg': 'RS256'})}.{enc(payload)}.signature"


class RemoteTokenTests(unittest.TestCase):
    SA = {'iss': 'https://uat-cluster.example', 'sub': 'system:serviceaccount:uat:release-readiness-viewer'}

    def test_clean_token_fixes_copy_paste_mistakes(self):
        import base64 as b64
        jwt = _make_jwt(self.SA)
        self.assertEqual(rr._clean_token(jwt + '\n'), jwt)                          # trailing newline
        self.assertEqual(rr._clean_token(f'  "{jwt}"  '), jwt)                      # quotes/spaces
        self.assertEqual(rr._clean_token(f'Bearer {jwt}'), jwt)                     # Bearer prefix
        self.assertEqual(rr._clean_token(b64.b64encode(jwt.encode()).decode()), jwt)  # still base64
        self.assertEqual(rr._clean_token(''), '')
        self.assertEqual(rr._clean_token('sha256~openshift-user-token'), 'sha256~openshift-user-token')

    def test_token_info_short_lived_expired(self):
        past = int((datetime.datetime.utcnow() - datetime.timedelta(hours=2)).timestamp())
        i = rr._token_info(_make_jwt({**self.SA, 'exp': past}))
        self.assertTrue(i['expired'])
        self.assertIn('short-lived', i['kind'])
        self.assertEqual(i['subject'], self.SA['sub'])

    def test_token_info_long_lived(self):
        i = rr._token_info(_make_jwt({'iss': 'kubernetes/serviceaccount',
                                      'kubernetes.io/serviceaccount/namespace': 'uat',
                                      'kubernetes.io/serviceaccount/service-account.name': 'viewer'}))
        self.assertFalse(i['expired'])
        self.assertIn('long-lived', i['kind'])
        self.assertEqual(i['subject'], 'system:serviceaccount:uat:viewer')

    def test_401_message_explains_expired_token(self):
        rr._unreachable_clusters.clear()
        past = int((datetime.datetime.utcnow() - datetime.timedelta(hours=3)).timestamp())
        with mock.patch.dict(os.environ, {'UAT_CLUSTER_API': 'https://10.0.0.5:443',
                                          'UAT_CLUSTER_TOKEN': _make_jwt({**self.SA, 'exp': past}) + '\n'}):
            api_client, err = rr._get_uat_api_client()
        self.assertIsNone(err)
        self.assertFalse(api_client.default_headers['Authorization'].endswith('\n'))
        apps = mock.MagicMock()
        apps.list_namespaced_deployment.side_effect = rr.client.exceptions.ApiException(status=401, reason='Unauthorized')
        with mock.patch.object(rr.client, 'AppsV1Api', return_value=apps):
            with self.assertRaises(rr.ClusterUnreachable) as ctx:
                rr._probe_cluster(api_client, 'uat-ns', 'uat-remote')
        msg = str(ctx.exception)
        self.assertIn('HTTP 401', msg)
        self.assertIn('EXPIRED', msg)
        self.assertIn('release-readiness-viewer', msg)
        self.assertIn('uat-viewer-setup.yaml', msg)
        rr._unreachable_clusters.clear()

    def test_token_info_endpoint_never_leaks_token(self):
        jwt = _make_jwt(self.SA)
        with mock.patch.dict(os.environ, {'UAT_CLUSTER_API': 'https://10.0.0.5:443', 'UAT_CLUSTER_TOKEN': jwt}):
            r = rr.app.test_client().get('/api/remote-clusters/token-info')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(jwt, r.get_data(as_text=True))
        uat = r.get_json()['clusters']['UAT']
        self.assertEqual(uat['subject'], self.SA['sub'])
        self.assertEqual(uat['issuer'], self.SA['iss'])


# ════════════════════════════════════════════════════════════════════════════
def _make_jwt(payload):
    import base64 as b64
    enc = lambda d: b64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip('=')
    return f"{enc({'alg': 'RS256'})}.{enc(payload)}.signature"


class RemoteTokenTests(unittest.TestCase):
    SA = {'iss': 'https://uat-cluster.example', 'sub': 'system:serviceaccount:uat:release-readiness-viewer'}

    def test_clean_token_fixes_copy_paste_mistakes(self):
        import base64 as b64
        jwt = _make_jwt(self.SA)
        self.assertEqual(rr._clean_token(jwt + '\n'), jwt)                          # trailing newline
        self.assertEqual(rr._clean_token(f'  "{jwt}"  '), jwt)                      # quotes/spaces
        self.assertEqual(rr._clean_token(f'Bearer {jwt}'), jwt)                     # Bearer prefix
        self.assertEqual(rr._clean_token(b64.b64encode(jwt.encode()).decode()), jwt)  # still base64
        self.assertEqual(rr._clean_token(''), '')
        self.assertEqual(rr._clean_token('sha256~openshift-user-token'), 'sha256~openshift-user-token')

    def test_token_info_short_lived_expired(self):
        past = int(time.time()) - 2 * 3600
        i = rr._token_info(_make_jwt({**self.SA, 'exp': past}))
        self.assertTrue(i['expired'])
        self.assertIn('short-lived', i['kind'])
        self.assertEqual(i['subject'], self.SA['sub'])

    def test_token_info_long_lived(self):
        i = rr._token_info(_make_jwt({'iss': 'kubernetes/serviceaccount',
                                      'kubernetes.io/serviceaccount/namespace': 'uat',
                                      'kubernetes.io/serviceaccount/service-account.name': 'viewer'}))
        self.assertFalse(i['expired'])
        self.assertIn('long-lived', i['kind'])
        self.assertEqual(i['subject'], 'system:serviceaccount:uat:viewer')

    def test_401_message_explains_expired_token(self):
        rr._unreachable_clusters.clear()
        past = int(time.time()) - 3 * 3600
        with mock.patch.dict(os.environ, {'UAT_CLUSTER_API': 'https://10.0.0.5:443',
                                          'UAT_CLUSTER_TOKEN': _make_jwt({**self.SA, 'exp': past}) + '\n'}):
            api_client, err = rr._get_uat_api_client()
        self.assertIsNone(err)
        self.assertFalse(api_client.default_headers['Authorization'].endswith('\n'))
        apps = mock.MagicMock()
        apps.list_namespaced_deployment.side_effect = rr.client.exceptions.ApiException(status=401, reason='Unauthorized')
        with mock.patch.object(rr.client, 'AppsV1Api', return_value=apps):
            with self.assertRaises(rr.ClusterUnreachable) as ctx:
                rr._probe_cluster(api_client, 'uat-ns', 'uat-remote')
        msg = str(ctx.exception)
        self.assertIn('HTTP 401', msg)
        self.assertIn('EXPIRED', msg)
        self.assertIn('release-readiness-viewer', msg)
        self.assertIn('uat-viewer-setup.yaml', msg)
        rr._unreachable_clusters.clear()

    def test_token_info_endpoint_never_leaks_token(self):
        jwt = _make_jwt(self.SA)
        with mock.patch.dict(os.environ, {'UAT_CLUSTER_API': 'https://10.0.0.5:443', 'UAT_CLUSTER_TOKEN': jwt}):
            r = rr.app.test_client().get('/api/remote-clusters/token-info')
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(jwt, r.get_data(as_text=True))
        uat = r.get_json()['clusters']['UAT']
        self.assertEqual(uat['subject'], self.SA['sub'])
        self.assertEqual(uat['issuer'], self.SA['iss'])


# ════════════════════════════════════════════════════════════════════════════
def fake_helm_cronjob(name, release, image='reg/team/report-gen:v1.0.2', chart='report-jobs-0.1.0'):
    cj = fake_cronjob(name)
    cj.metadata.labels = {'helm.sh/chart': chart, 'app.kubernetes.io/instance': release}
    cj.metadata.annotations = {'meta.helm.sh/release-name': release}
    cj.spec.job_template.spec.template.spec.containers = [_container(image)]
    return cj


class HelmGroupingTests(unittest.TestCase):
    """Several CronJobs/Jobs rendered by ONE Helm chart → one entry (release name)."""

    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        rr._cache.clear()
        self.client = rr.app.test_client()
        future = (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat()
        self._cut = mock.patch.object(rr, '_effective_cutoff', return_value=future)
        self._cut.start()
        rr._write_board(rr._new_board())
        self.jobs = [fake_helm_cronjob(n, 'report-jobs') for n in ('report-daily', 'report-weekly', 'report-monthly')]

    def tearDown(self):
        self._cut.stop()
        rr._cache.clear()

    def test_release_detection(self):
        md = NS(annotations={'meta.helm.sh/release-name': 'rel-a'}, labels={'app.kubernetes.io/instance': 'x'})
        self.assertEqual(rr._helm_release_of(md), 'rel-a')                      # annotation wins
        self.assertEqual(rr._helm_release_of(NS(labels={'app.kubernetes.io/instance': 'rel-b'})), 'rel-b')
        self.assertIsNone(rr._helm_release_of(NS(labels={})))

    def test_three_cronjobs_same_chart_become_one(self):
        svcs = [rr._cronjob_to_service(cj) for cj in self.jobs]
        out = rr._group_helm_workloads(svcs + [{'name': 'api', 'kind': 'Deployment'}])
        self.assertEqual([s['name'] for s in out], ['report-jobs', 'api'])
        g = out[0]
        self.assertEqual(g['kind'], 'CronJob')
        self.assertEqual(g['group_size'], 3)
        self.assertEqual(g['workloads'], ['report-daily', 'report-monthly', 'report-weekly'])
        self.assertEqual((g['image_tag'], g['helm_version']), ('v1.0.2', 'report-jobs-0.1.0'))

    def test_different_image_not_merged(self):
        svcs = [rr._cronjob_to_service(cj) for cj in self.jobs[:2]]
        svcs.append(rr._cronjob_to_service(fake_helm_cronjob('report-adhoc', 'report-jobs',
                                                              image='reg/team/other:v9')))
        out = rr._group_helm_workloads(svcs)
        self.assertEqual(sorted(s['name'] for s in out), ['report-adhoc', 'report-jobs'])

    def test_single_job_and_no_release_unchanged(self):
        one = [rr._cronjob_to_service(self.jobs[0]), rr._cronjob_to_service(fake_cronjob('plain'))]
        self.assertEqual([s['name'] for s in rr._group_helm_workloads(one)], ['report-daily', 'plain'])

    def test_name_clash_with_deployment(self):
        svcs = [rr._cronjob_to_service(cj) for cj in self.jobs] + [{'name': 'report-jobs', 'kind': 'Deployment'}]
        names = [s['name'] for s in rr._group_helm_workloads(svcs)]
        self.assertIn('report-jobs-jobs', names)
        self.assertIn('report-jobs', names)

    def test_grouping_can_be_disabled(self):
        svcs = [rr._cronjob_to_service(cj) for cj in self.jobs]
        with mock.patch.object(rr, 'HELM_GROUP_KINDS', set()):
            self.assertEqual(len(rr._group_helm_workloads(svcs)), 3)

    def _k8s(self):
        apps, batch = mock.MagicMock(), mock.MagicMock()
        for m in ('list_namespaced_deployment', 'list_namespaced_stateful_set', 'list_namespaced_daemon_set'):
            getattr(apps, m).return_value = NS(items=[])
        for m in ('read_namespaced_deployment', 'read_namespaced_stateful_set', 'read_namespaced_daemon_set'):
            getattr(apps, m).side_effect = rr.client.exceptions.ApiException(status=404)
        batch.list_namespaced_cron_job.return_value = NS(items=self.jobs)
        batch.list_namespaced_job.return_value = NS(items=[])
        batch.read_namespaced_job.side_effect = rr.client.exceptions.ApiException(status=404)
        by_name = {cj.metadata.name: cj for cj in self.jobs}

        def read_cj(name, ns):
            if name in by_name:
                return by_name[name]
            raise rr.client.exceptions.ApiException(status=404)
        batch.read_namespaced_cron_job.side_effect = read_cj
        return apps, batch

    def test_nominate_dropdown_and_nomination_of_group(self):
        apps, batch = self._k8s()
        with mock.patch.object(rr.client, 'AppsV1Api', return_value=apps), \
             mock.patch.object(rr.client, 'BatchV1Api', return_value=batch), \
             mock.patch.object(rr, '_cache_get', return_value=None), mock.patch.object(rr, '_cache_set'):
            svcs = self.client.get('/api/services?namespace=uat-ns').get_json()['services']
            self.assertEqual([s['name'] for s in svcs if s['kind'] == 'CronJob'], ['report-jobs'])
            r = self.client.post('/api/release/nominate', json={'service_name': 'report-jobs', 'nominated_by': 'u'})
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            rec = rr._read_board()['services']['report-jobs']
            self.assertEqual((rec['kind'], rec['image_tag']), ('CronJob', 'v1.0.2'))
            self.assertEqual(rec['workloads'], ['report-daily', 'report-monthly', 'report-weekly'])
            # Drift reads a real member CronJob, not the (non-existent) release name
            d = self.client.get('/api/release/drift?namespace=uat-ns').get_json()
        item = [i for i in d['drift_items'] if i['service'] == 'report-jobs'][0]
        self.assertEqual(item['drift_status'], 'match')
        self.assertEqual(batch.read_namespaced_cron_job.call_args[0][0], 'report-daily')

    def test_version_yaml_has_single_app_for_group(self):
        b = rr._read_board()
        b['services']['report-jobs'] = {'name': 'report-jobs', 'kind': 'CronJob',
                                        'image': 'reg/team/report-gen:v1.0.2', 'image_tag': 'v1.0.2',
                                        'helm_version': 'report-jobs-0.1.0',
                                        'workloads': ['report-daily', 'report-monthly', 'report-weekly']}
        rr._write_board(b)
        apps = rr._build_apps_manifest(b, [])[0]
        self.assertEqual(apps, {'report-gen': {'image_version': 'v1.0.2', 'helm_version': '0.1.0'}})


# ════════════════════════════════════════════════════════════════════════════
class VersionYamlExcludeTests(unittest.TestCase):
    """Infra Deployments/StatefulSets (redis, jaeger, httpd, prometheus, python…) are
    never written to version.yaml."""
    PROD = [
        {'name': 'billing-service', 'kind': 'Deployment', 'image': 'r/billing:v2.3.3', 'image_tag': 'v2.3.3',
         'helm_version': 'billing-chart-0.5.0'},
        {'name': 'redis-master', 'kind': 'StatefulSet', 'image': 'r/redis:7.2.4', 'image_tag': '7.2.4',
         'helm_version': 'redis-18.6.1'},
        {'name': 'Jaeger-Collector', 'kind': 'Deployment', 'image': 'r/jaeger-collector:1.53', 'image_tag': '1.53'},
        {'name': 'httpd-proxy', 'kind': 'Deployment', 'image': 'r/httpd:2.4', 'image_tag': '2.4'},
        {'name': 'prometheus-server', 'kind': 'Deployment', 'image': 'r/prometheus:2.48', 'image_tag': '2.48'},
        {'name': 'python-utils', 'kind': 'Deployment', 'image': 'r/python:3.12', 'image_tag': '3.12'},
        {'name': 'python-batch', 'kind': 'CronJob', 'image': 'r/pybatch:v1', 'image_tag': 'v1'},  # other kind
    ]

    def test_defaults(self):
        self.assertEqual(rr.VERSION_YAML_EXCLUDE_PREFIXES, ('redis', 'jaeger', 'httpd', 'prometheus', 'python'))
        self.assertEqual(rr.VERSION_YAML_EXCLUDE_KINDS, {'Deployment', 'StatefulSet'})

    def test_infra_excluded_from_prod_versions(self):
        excluded = []
        apps, _, _ = rr._build_apps_manifest({'services': {}}, self.PROD, excluded)
        self.assertEqual(set(apps), {'billing', 'pybatch'})   # CronJob not covered by the kind rule
        self.assertEqual(len(excluded), 5)
        self.assertTrue(any(e.startswith('Jaeger-Collector') for e in excluded), 'case-insensitive')

    def test_nominated_infra_also_excluded(self):
        board = {'services': {'redis-master': {'kind': 'StatefulSet', 'image': 'r/redis:7.4', 'image_tag': '7.4'},
                              'billing-service': {'kind': 'Deployment', 'image': 'r/billing:v2.4.1',
                                                  'image_tag': 'v2.4.1'}}}
        excluded = []
        apps, _, _ = rr._build_apps_manifest(board, self.PROD, excluded)
        self.assertNotIn('redis', apps)
        self.assertEqual(apps['billing']['image_version'], 'v2.4.1')
        self.assertIn('redis-master (StatefulSet, board)', excluded)
        self.assertNotIn('redis-master (StatefulSet, production)', excluded, 'reported once')

    def test_rule_configurable_and_disableable(self):
        with mock.patch.object(rr, 'VERSION_YAML_EXCLUDE_PREFIXES', ()):
            self.assertIn('redis', rr._build_apps_manifest({'services': {}}, self.PROD)[0])
        with mock.patch.object(rr, 'VERSION_YAML_EXCLUDE_KINDS', {'Deployment', 'StatefulSet', 'CronJob'}):
            self.assertNotIn('pybatch', rr._build_apps_manifest({'services': {}}, self.PROD)[0])

    def test_e2e_build_reports_excluded(self):
        with mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=(self.PROD, None)):
            built = rr._build_e2e_apps({'services': {}})
        self.assertNotIn('redis', built['yaml'])
        self.assertEqual(len(built['excluded']), 5)


# ════════════════════════════════════════════════════════════════════════════
def _cfg_obj(kind, name, release, chart='edge-gateway-1.4.0', ready=True, argo=False):
    labels = {'app.kubernetes.io/instance': release}
    if chart:
        labels['helm.sh/chart'] = chart
    md = {'name': name, 'labels': labels}
    if not argo:
        md['annotations'] = {'meta.helm.sh/release-name': release}
    obj = {'kind': kind, 'metadata': md}
    if kind == 'Certificate':
        obj['status'] = {'conditions': [{'type': 'Ready', 'status': 'True' if ready else 'False'}]}
    return obj


class ConfigOnlyHelmChartTests(unittest.TestCase):
    """Charts with only Gateway/VirtualService/AuthorizationPolicy/Certificate (no image)."""

    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        rr._cache.clear()
        self.client = rr.app.test_client()
        future = (datetime.datetime.utcnow() + datetime.timedelta(days=1)).isoformat()
        self._cut = mock.patch.object(rr, '_effective_cutoff', return_value=future)
        self._cut.start()
        rr._write_board(rr._new_board())
        self.objects = {
            'gateways': [_cfg_obj('Gateway', 'edge-gateway', 'edge-gateway')],
            'virtualservices': [_cfg_obj('VirtualService', 'edge-gateway', 'edge-gateway'),
                                _cfg_obj('VirtualService', 'billing-vs', 'billing', chart='billing-chart-0.6.0')],
            'authorizationpolicies': [_cfg_obj('AuthorizationPolicy', 'edge-gateway-authz', 'edge-gateway')],
            'certificates': [_cfg_obj('Certificate', 'edge-gateway-tls', 'edge-gateway')],
        }

    def tearDown(self):
        self._cut.stop()
        rr._cache.clear()

    def _custom_api(self, forbidden=()):
        co = mock.MagicMock()

        def lst(group, version, ns, plural, **kw):
            if plural in forbidden:
                raise rr.client.exceptions.ApiException(status=403, reason='Forbidden')
            return {'items': self.objects.get(plural, [])}
        co.list_namespaced_custom_object.side_effect = lst
        return mock.patch.object(rr.client, 'CustomObjectsApi', return_value=co)

    def test_discovers_chart_only_release(self):
        with self._custom_api():
            charts = rr._discover_config_charts(None, 'ns', workload_releases={'billing'})
        self.assertEqual([c['name'] for c in charts], ['edge-gateway'])   # 'billing' has workloads
        c = charts[0]
        self.assertEqual((c['kind'], c['image'], c['image_tag'], c['helm_version']),
                         ('HelmChart', '', '1.4.0', 'edge-gateway-1.4.0'))
        self.assertEqual(c['resources'], ['AuthorizationPolicy/edge-gateway-authz', 'Certificate/edge-gateway-tls',
                                          'Gateway/edge-gateway', 'VirtualService/edge-gateway'])
        self.assertEqual(c['rollout_status'], 'running')

    def test_argo_cd_instance_label_only(self):
        self.objects = {'gateways': [_cfg_obj('Gateway', 'gw', 'edge-gateway', argo=True)]}
        with self._custom_api():
            self.assertEqual(rr._discover_config_charts(None, 'ns')[0]['name'], 'edge-gateway')

    def test_certificate_not_ready_degrades(self):
        self.objects['certificates'] = [_cfg_obj('Certificate', 'edge-gateway-tls', 'edge-gateway', ready=False)]
        with self._custom_api():
            c = rr._discover_config_charts(None, 'ns', {'billing'})[0]
        self.assertEqual(c['rollout_status'], 'degraded')
        self.assertIn('not Ready', c['rollout_detail'])

    def test_rbac_or_missing_crd_never_breaks_listing(self):
        with self._custom_api(forbidden={'certificates', 'authorizationpolicies'}):
            c = rr._discover_config_charts(None, 'ns', {'billing'})
        self.assertEqual(c[0]['resources'], ['Gateway/edge-gateway', 'VirtualService/edge-gateway'])

    def test_listed_in_services_and_nominated(self):
        apps, batch = mock.MagicMock(), mock.MagicMock()
        for m in ('list_namespaced_deployment', 'list_namespaced_stateful_set', 'list_namespaced_daemon_set'):
            getattr(apps, m).return_value = NS(items=[])
        for m in ('read_namespaced_deployment', 'read_namespaced_stateful_set', 'read_namespaced_daemon_set'):
            getattr(apps, m).side_effect = rr.client.exceptions.ApiException(status=404)
        batch.list_namespaced_cron_job.return_value = NS(items=[])
        batch.list_namespaced_job.return_value = NS(items=[])
        for m in ('read_namespaced_cron_job', 'read_namespaced_job'):
            getattr(batch, m).side_effect = rr.client.exceptions.ApiException(status=404)
        with self._custom_api(), \
             mock.patch.object(rr.client, 'AppsV1Api', return_value=apps), \
             mock.patch.object(rr.client, 'BatchV1Api', return_value=batch), \
             mock.patch.object(rr, '_cache_get', return_value=None), mock.patch.object(rr, '_cache_set'):
            svcs = self.client.get('/api/services?namespace=ns').get_json()['services']
            self.assertIn('edge-gateway', [s['name'] for s in svcs if s['kind'] == 'HelmChart'])
            r = self.client.post('/api/release/nominate', json={'service_name': 'edge-gateway', 'nominated_by': 'dev'})
            self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
            rec = rr._read_board()['services']['edge-gateway']
            self.assertEqual((rec['kind'], rec['image_tag'], rec['helm_version']),
                             ('HelmChart', '1.4.0', 'edge-gateway-1.4.0'))
            self.assertEqual(len(rec['resources']), 4)
            d = self.client.get('/api/release/drift?namespace=ns').get_json()
        item = [i for i in d['drift_items'] if i['service'] == 'edge-gateway'][0]
        self.assertEqual((item['live_tag'], item['drift_status']), ('1.4.0', 'match'))

    def test_version_yaml_helm_version_only(self):
        board = {'services': {'edge-gateway': {'kind': 'HelmChart', 'image': '', 'image_tag': '1.5.0',
                                               'helm_version': 'edge-gateway-1.5.0'}}}
        prod = [{'name': 'edge-gateway', 'kind': 'HelmChart', 'image': '', 'image_tag': '1.4.0',
                 'helm_version': 'edge-gateway-1.4.0'},
                {'name': 'other-config', 'kind': 'HelmChart', 'image': '', 'image_tag': '2.0.0',
                 'helm_version': 'other-config-2.0.0'}]
        apps = rr._build_apps_manifest(board, prod)[0]
        self.assertEqual(apps['edge-gateway'], {'image_version': '', 'helm_version': '1.5.0'})   # nominated wins
        self.assertEqual(apps['other-config'], {'image_version': '', 'helm_version': '2.0.0'})
        self.assertIn('edge-gateway:\n    image_version: ""\n    helm_version: "1.5.0"', rr._format_apps_yaml(apps))

    def test_custom_component_of_type_helmchart_goes_to_version_yaml(self):
        # Fallback when labels are missing: CUSTOM_COMPONENTS=edge-gateway:HelmChart:Ingress config
        board = {'services': {'edge-gateway': {'kind': 'HelmChart', 'is_custom': True, 'image': '',
                                               'image_tag': '1.6.0', 'helm_version': None},
                              'spark-etl': {'kind': 'Spark', 'is_custom': True, 'image_tag': '3.1'}}}
        apps = rr._build_apps_manifest(board, [])[0]
        self.assertEqual(apps, {'edge-gateway': {'image_version': '', 'helm_version': '1.6.0'}})

    def test_name_clash_keeps_real_release_for_yaml_and_drift(self):
        # Display name gets '-config' when a workload already uses the release name;
        # version.yaml key + live lookup must still use the real release name.
        with self._custom_api():
            c = rr._discover_config_charts(None, 'ns', {'billing'}, taken_names={'edge-gateway'})[0]
        self.assertEqual((c['name'], c['helm_release']), ('edge-gateway-config', 'edge-gateway'))
        board = {'services': {c['name']: {**c, 'image_tag': '1.4.0'}}}
        self.assertEqual(list(rr._build_apps_manifest(board, [])[0]), ['edge-gateway'])
        with self._custom_api():
            self.assertEqual(rr._config_chart_live_version(None, 'ns', c['name'], {'helm_release': 'edge-gateway'}),
                             '1.4.0')

    def test_mixed_chart_versions_pick_highest_numerically(self):
        self.objects = {'gateways': [_cfg_obj('Gateway', 'a', 'edge', chart='edge-1.9.0'),
                                     _cfg_obj('Gateway', 'b', 'edge', chart='edge-1.10.0')]}
        with self._custom_api():
            c = rr._discover_config_charts(None, 'ns')[0]
        self.assertEqual(c['image_tag'], '1.10.0')
        self.assertIn('mixed chart versions', c['rollout_detail'])

    def test_chart_without_label_gives_clear_422(self):
        self.objects = {'gateways': [_cfg_obj('Gateway', 'gw', 'nolabel', chart=None)]}
        apps, batch = mock.MagicMock(), mock.MagicMock()
        for m in ('read_namespaced_deployment', 'read_namespaced_stateful_set', 'read_namespaced_daemon_set'):
            getattr(apps, m).side_effect = rr.client.exceptions.ApiException(status=404)
        for m in ('read_namespaced_cron_job', 'read_namespaced_job'):
            getattr(batch, m).side_effect = rr.client.exceptions.ApiException(status=404)
        for m in ('list_namespaced_deployment', 'list_namespaced_stateful_set', 'list_namespaced_daemon_set'):
            getattr(apps, m).return_value = NS(items=[])
        batch.list_namespaced_cron_job.return_value = NS(items=[])
        batch.list_namespaced_job.return_value = NS(items=[])
        with self._custom_api(), mock.patch.object(rr.client, 'AppsV1Api', return_value=apps), \
             mock.patch.object(rr.client, 'BatchV1Api', return_value=batch):
            r = self.client.post('/api/release/nominate', json={'service_name': 'nolabel', 'nominated_by': 'dev'})
        self.assertEqual(r.status_code, 422)
        self.assertIn('helm.sh/chart', r.get_json()['error'])
        self.assertNotIn('nolabel', rr._read_board()['services'])

    def test_kind_derived_from_plural(self):
        # Without an explicit ":Kind", the singular of the plural is used (…ies → …y)
        self.assertEqual(rr._parse_config_chart_resources('security.istio.io/v1/authorizationpolicies')[0][3],
                         'Authorizationpolicy')

    def test_discovery_can_be_disabled(self):
        with mock.patch.object(rr, 'CONFIG_CHART_RESOURCES', []):
            self.assertEqual(rr._discover_config_charts(None, 'ns'), [])

    def test_config_parser(self):
        self.assertEqual(rr._parse_config_chart_resources('networking.istio.io/v1/gateways:Gateway,bad,x/y/zs'),
                         [('networking.istio.io', 'v1', 'gateways', 'Gateway'), ('x', 'y', 'zs', 'Z')])


# ════════════════════════════════════════════════════════════════════════════
class AppsExportTests(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(rr.BOARD_DATA_DIR, ignore_errors=True)
        os.makedirs(rr.BOARD_DATA_DIR, exist_ok=True)
        self.client = rr.app.test_client()

    def test_chart_version_only(self):
        self.assertEqual(rr._chart_version_only('billing-chart-0.5.0'), '0.5.0')
        self.assertEqual(rr._chart_version_only('1.2.3'), '1.2.3')
        self.assertEqual(rr._chart_version_only('my-chart-v2.0.0-rc.1'), 'v2.0.0-rc.1')
        self.assertEqual(rr._chart_version_only(None), '')

    def test_build_apps_versions_nominations_win(self):
        board = {'services': {
            'billing': {'image_tag': 'v2.4.0', 'helm_version': 'billing-chart-0.6.0'},
            'spark-job': {'is_custom': True, 'image_tag': '1.0'}}}
        prod = [{'name': 'billing', 'image_tag': 'v2.3.3', 'helm_version': 'billing-chart-0.5.0'},
                {'name': 'auth', 'image_tag': 'v2.7.0', 'helm_version': 'auth-chart-0.8.0'}]
        apps = rr._build_apps_versions(board, prod)
        self.assertEqual(apps['billing'], {'image_version': 'v2.4.0', 'helm_version': '0.6.0'})
        self.assertEqual(apps['auth'], {'image_version': 'v2.7.0', 'helm_version': '0.8.0'})
        self.assertNotIn('spark-job', apps)

    def test_export_endpoint(self):
        b = rr._new_board()
        b['services'] = {'billing': {'image_tag': 'v2.4.0', 'helm_version': 'billing-chart-0.6.0'}}
        rr._write_board(b)
        prod = [{'name': 'auth', 'image_tag': 'v2.7.0', 'helm_version': 'auth-chart-0.8.0'}]
        with mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=(prod, None)):
            r = self.client.get('/api/release/export/apps')
        self.assertEqual(r.status_code, 200)
        import yaml
        data = yaml.safe_load(r.get_data(as_text=True))
        self.assertEqual(set(data['apps']), {'auth', 'billing'})
        self.assertIn('attachment; filename=apps-version-', r.headers['Content-Disposition'])

    def test_export_fails_cleanly_without_prod(self):
        rr._write_board(rr._new_board())
        with mock.patch.object(rr, '_fetch_prod_services_or_error', return_value=([], 'Production cluster is not reachable: test')):
            r = self.client.get('/api/release/export/apps')
        self.assertEqual(r.status_code, 424)
        self.assertIn('not reachable', r.get_json()['error'])


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
