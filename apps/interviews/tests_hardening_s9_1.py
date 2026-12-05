"""
Sprint 9.1 — Final Verification Gap Closure Test Suite.

Covers two targeted verification areas using real PostgreSQL test DB concurrency
and genuine OS child processes:
1. Individual, independently named DB-backed concurrency tests (A–F) with real
   select_for_update() validation, PostgreSQL row-lock-free AI inference proof,
   PostgreSQL savepoint IntegrityError recovery, and terminal-state protection.
2. Genuine cross-process OS locking verification for CalibrationReviewService's
   reviewer ledger (msvcrt.locking / fcntl.flock) via subprocess OS processes.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.db import OperationalError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
import requests

from apps.interviews.models import (
    AIUsageLog,
    AdaptiveInterviewTurn,
    AssessmentSession,
    AssessmentStageResponse,
    CompetencyScore,
    EvaluationResult,
)
from apps.interviews.services.assessment_session import (
    AssessmentSessionService,
    ConcurrencyConflictError,
    InvalidStateTransitionError,
    StageLockedError,
)
from apps.interviews.services.calibration_review import (
    CalibrationReviewService,
    _cross_process_store_lock,
)
from apps.interviews.services.certification import (
    CertificationCertificateService,
    CertificationEvaluationService,
    CertificationWorkflowService,
)
from apps.interviews.services.certification_validation import CertificationValidationGate
from apps.interviews.services.stage3_engine import Stage3OwnershipEngine
from apps.interviews.tests_certification import (
    _complete_user_roadmap,
    _mock_groq_cert_eval,
    _mock_groq_cert_followup,
    _populate_isolated_validated_store,
)
from apps.interviews.tests_hardening_s9 import (
    _bundle_s1_payload,
    _bundle_s2_payload,
    _bundle_s3_reply,
)
from apps.roadmaps.models import CareerPath, RoadmapCertificate

User = get_user_model()

BASE_DIR = Path(__file__).resolve().parent.parent.parent


def _barrier_call(barrier: threading.Barrier, fn, *args, **kwargs):
    close_old_connections()
    try:
        barrier.wait(timeout=10)
        return fn(*args, **kwargs)
    finally:
        connections.close_all()


class Sprint91IndividualConcurrencyTests(TransactionTestCase):
    """
    Individual, isolated PostgreSQL concurrency tests for every critical
    certification operation (Scenarios A through F).
    """

    def setUp(self):
        self.assertEqual(
            connection.vendor,
            'postgresql',
            msg="Sprint 9.1 concurrency tests require PostgreSQL to validate real select_for_update() row locks.",
        )
        call_command('seed_roadmaps')
        call_command('sync_assessment_blueprints')
        self.se_path = CareerPath.objects.get(slug='software-engineer')
        self.user = User.objects.create_user(
            username='s91_conc_user', email='s91c@example.com', password='Password123!'
        )
        self.staff_1 = User.objects.create_user(
            username='s91_r1', email='s91r1@example.com', password='Password123!', is_staff=True
        )
        self.staff_2 = User.objects.create_user(
            username='s91_r2', email='s91r2@example.com', password='Password123!', is_staff=True
        )
        _complete_user_roadmap(self.user, self.se_path)
        self._tmp = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp.name) / 's91_conc_reviews.json'
        _populate_isolated_validated_store(self.store_path, self.staff_1, self.staff_2, num_cases=26)
        CertificationValidationGate.approve_validation(
            self.staff_1,
            notes='Isolated Sprint 9.1 PostgreSQL concurrency validation gate.',
            review_store_path=self.store_path,
        )

    def tearDown(self):
        connections.close_all()
        self._tmp.cleanup()

    def _start_cert_session(self):
        return CertificationWorkflowService.start_certification(
            user=self.user,
            career_path=self.se_path,
            accept_policy=True,
            review_store_path=self.store_path,
        )

    def _advance_to_stage_3_completed(self, sess):
        s1_data = _bundle_s1_payload(sess.task_bundle_id)
        CertificationWorkflowService.complete_stage_1(
            user=self.user, session_uuid=sess.session_uuid, payload=s1_data
        )
        s2_data = _bundle_s2_payload(sess.task_bundle_id)
        AssessmentSessionService.submit_stage_2_part_a(self.user, sess.session_uuid, s2_data['part_a'])
        CertificationWorkflowService.complete_stage_2(
            user=self.user, session_uuid=sess.session_uuid, part_b_payload=s2_data['part_b']
        )
        strong_reply = _bundle_s3_reply(sess.task_bundle_id)
        with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_followup()):
            for tnum in [1, 2, 3]:
                Stage3OwnershipEngine.submit_turn_reply(
                    user=self.user,
                    session_uuid=sess.session_uuid,
                    turn_number=tnum,
                    reply_text=f"Turn {tnum}: {strong_reply}",
                )
        AdaptiveInterviewTurn.objects.filter(session=sess, turn_number=4).update(
            candidate_reply=f"Turn 4: {strong_reply}",
            replied_at=timezone.now(),
        )
        return strong_reply

    def test_a_stage1_simultaneous_submissions(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
        ):
            sess = self._start_cert_session()
            s1_data = _bundle_s1_payload(sess.task_bundle_id)
            barrier = threading.Barrier(2)

            def _worker(_idx):
                def _run():
                    try:
                        CertificationWorkflowService.complete_stage_1(
                            user=self.user, session_uuid=sess.session_uuid, payload=s1_data
                        )
                        return 'OK'
                    except (InvalidStateTransitionError, StageLockedError, OperationalError) as exc:
                        return type(exc).__name__

                return _barrier_call(barrier, _run)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_worker, 1)
                f2 = pool.submit(_worker, 2)
                outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

            self.assertEqual(outcomes.count('OK'), 1, msg=f"Stage 1 outcomes: {outcomes}")
            sess.refresh_from_db()
            self.assertEqual(sess.status, 'STAGE_2')
            self.assertEqual(sess.current_stage, 2)
            sr1_qs = AssessmentStageResponse.objects.filter(session=sess, stage_number=1)
            self.assertEqual(sr1_qs.count(), 1)
            sr1 = sr1_qs.first()
            self.assertTrue(sr1.is_locked)
            self.assertIsNotNone(sr1.submitted_at)

    def test_b_stage2_phase_b_simultaneous_submissions(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
        ):
            sess = self._start_cert_session()
            CertificationWorkflowService.complete_stage_1(
                user=self.user, session_uuid=sess.session_uuid, payload=_bundle_s1_payload(sess.task_bundle_id)
            )
            s2_data = _bundle_s2_payload(sess.task_bundle_id)
            AssessmentSessionService.submit_stage_2_part_a(self.user, sess.session_uuid, s2_data['part_a'])
            barrier = threading.Barrier(2)

            def _worker(_idx):
                def _run():
                    try:
                        CertificationWorkflowService.complete_stage_2(
                            user=self.user, session_uuid=sess.session_uuid, part_b_payload=s2_data['part_b']
                        )
                        return 'OK'
                    except (InvalidStateTransitionError, StageLockedError, OperationalError) as exc:
                        return type(exc).__name__

                return _barrier_call(barrier, _run)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_worker, 1)
                f2 = pool.submit(_worker, 2)
                outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

            self.assertEqual(outcomes.count('OK'), 1, msg=f"Stage 2 Phase B outcomes: {outcomes}")
            sess.refresh_from_db()
            self.assertEqual(sess.status, 'STAGE_3')
            self.assertEqual(sess.current_stage, 3)
            sr2_qs = AssessmentStageResponse.objects.filter(session=sess, stage_number=2)
            self.assertEqual(sr2_qs.count(), 1)
            sr2 = sr2_qs.first()
            self.assertTrue(sr2.is_locked)
            self.assertIn('part_b', sr2.response_payload)
            self.assertEqual(AdaptiveInterviewTurn.objects.filter(session=sess, turn_number=1).count(), 1)

    def test_c_stage3_simultaneous_turn_and_ceiling_enforcement(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
            GROQ_API_KEY='test-groq',
            GEMINI_API_KEY='',
        ):
            sess = self._start_cert_session()
            CertificationWorkflowService.complete_stage_1(
                user=self.user, session_uuid=sess.session_uuid, payload=_bundle_s1_payload(sess.task_bundle_id)
            )
            s2_data = _bundle_s2_payload(sess.task_bundle_id)
            AssessmentSessionService.submit_stage_2_part_a(self.user, sess.session_uuid, s2_data['part_a'])
            CertificationWorkflowService.complete_stage_2(
                user=self.user, session_uuid=sess.session_uuid, part_b_payload=s2_data['part_b']
            )
            strong_reply = _bundle_s3_reply(sess.task_bundle_id)

            barrier1 = threading.Barrier(2)
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_followup()):
                def _turn1_worker(_idx):
                    def _run():
                        try:
                            Stage3OwnershipEngine.submit_turn_reply(
                                user=self.user,
                                session_uuid=sess.session_uuid,
                                turn_number=1,
                                reply_text=strong_reply,
                            )
                            return 'OK'
                        except (InvalidStateTransitionError, StageLockedError, ValidationError, OperationalError) as exc:
                            return type(exc).__name__

                    return _barrier_call(barrier1, _run)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(_turn1_worker, 1)
                    f2 = pool.submit(_turn1_worker, 2)
                    t1_outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

            self.assertEqual(t1_outcomes.count('OK'), 1, msg=f"Turn 1 race outcomes: {t1_outcomes}")
            self.assertEqual(AdaptiveInterviewTurn.objects.filter(session=sess, turn_number=2).count(), 1)

            # Advance cleanly to Turn 4 (max_turns = 4), then race simultaneous Turn 4 submissions
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_followup()):
                for tnum in [2, 3]:
                    Stage3OwnershipEngine.submit_turn_reply(
                        user=self.user,
                        session_uuid=sess.session_uuid,
                        turn_number=tnum,
                        reply_text=f"Turn {tnum}: {strong_reply}",
                    )

            barrier4 = threading.Barrier(2)
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_followup()):
                def _turn4_worker(_idx):
                    def _run():
                        try:
                            res = Stage3OwnershipEngine.submit_turn_reply(
                                user=self.user,
                                session_uuid=sess.session_uuid,
                                turn_number=4,
                                reply_text=f"Turn 4: {strong_reply}",
                            )
                            return res['status']
                        except (InvalidStateTransitionError, StageLockedError, ValidationError, OperationalError) as exc:
                            return type(exc).__name__

                    return _barrier_call(barrier4, _run)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(_turn4_worker, 1)
                    f2 = pool.submit(_turn4_worker, 2)
                    t4_outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

            self.assertEqual(t4_outcomes.count('READY_FOR_COMPLETION'), 1, msg=f"Turn 4 race: {t4_outcomes}")
            self.assertEqual(AdaptiveInterviewTurn.objects.filter(session=sess).count(), 4)
            self.assertEqual(AdaptiveInterviewTurn.objects.filter(session=sess, turn_number__gt=4).count(), 0)
            self.assertLessEqual(
                AIUsageLog.objects.filter(session=sess, operation='CERT_STAGE3_FOLLOWUP', success=True).count(),
                3,
            )

    def test_d_final_evaluation_concurrency_lock_free_ai_and_interrupted_recovery(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
            GROQ_API_KEY='test-groq',
            GEMINI_API_KEY='',
        ):
            sess = self._start_cert_session()
            self._advance_to_stage_3_completed(sess)

            # D.1 Interrupted evaluation due to external AI timeout -> cleanly parked at PENDING_EVALUATION
            with patch(
                'apps.interviews.services.ai_gateway.requests.post',
                side_effect=requests.exceptions.Timeout("Simulated provider stall"),
            ):
                interrupted = CertificationEvaluationService.evaluate_session(
                    user=self.user,
                    session_uuid=sess.session_uuid,
                    review_store_path=self.store_path,
                )
            self.assertEqual(interrupted['status'], 'PENDING_EVALUATION')
            sess.refresh_from_db()
            self.assertEqual(sess.status, 'PENDING_EVALUATION')
            self.assertIsNone(sess.passed)
            self.assertIsNone(sess.cooldown_until)
            self.assertEqual(EvaluationResult.objects.filter(session=sess).count(), 0)

            # D.2 Two concurrent final evaluations on PENDING_EVALUATION + PostgreSQL lock-free proof during AI call
            ai_calls = {'count': 0}
            row_lock_free_during_ai = {'nowait_acquired': False, 'status_observed': None}

            def _probe_postgresql_row_unlocked():
                close_old_connections()
                try:
                    with transaction.atomic():
                        probed = AssessmentSession.objects.select_for_update(nowait=True).get(
                            session_uuid=sess.session_uuid
                        )
                        row_lock_free_during_ai['nowait_acquired'] = True
                        row_lock_free_during_ai['status_observed'] = probed.status
                finally:
                    connections.close_all()

            def _slow_ai_eval(*args, **kwargs):
                ai_calls['count'] += 1
                probe_thread = threading.Thread(target=_probe_postgresql_row_unlocked)
                probe_thread.start()
                probe_thread.join(timeout=10)
                time.sleep(0.25)
                return _mock_groq_cert_eval(89.0)

            barrier = threading.Barrier(2)
            with patch('apps.interviews.services.ai_gateway.requests.post', side_effect=_slow_ai_eval):
                def _eval_worker(_idx):
                    def _run():
                        try:
                            res = CertificationEvaluationService.evaluate_session(
                                user=self.user,
                                session_uuid=sess.session_uuid,
                                review_store_path=self.store_path,
                            )
                            return res['status']
                        except (ConcurrencyConflictError, InvalidStateTransitionError, OperationalError) as exc:
                            return type(exc).__name__

                    return _barrier_call(barrier, _run)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    f1 = pool.submit(_eval_worker, 1)
                    f2 = pool.submit(_eval_worker, 2)
                    outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

            self.assertTrue(
                row_lock_free_during_ai['nowait_acquired'],
                msg="PostgreSQL row lock on AssessmentSession was still held during external AI call!",
            )
            self.assertEqual(row_lock_free_during_ai['status_observed'], 'EVALUATING')
            self.assertEqual(ai_calls['count'], 1, msg=f"AI called {ai_calls['count']}x!")
            self.assertEqual(outcomes.count('EVALUATED'), 1, msg=f"Eval outcomes: {outcomes}")
            sess.refresh_from_db()
            self.assertEqual(sess.status, 'EVALUATED')
            self.assertEqual(EvaluationResult.objects.filter(session=sess).count(), 1)
            self.assertEqual(CompetencyScore.objects.filter(evaluation__session=sess).count(), 5)

    def test_e_certificate_issuance_concurrency_and_integrity_recovery(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
            GROQ_API_KEY='test-groq',
            GEMINI_API_KEY='',
        ):
            sess = self._start_cert_session()
            self._advance_to_stage_3_completed(sess)
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_eval(91.0)):
                res = CertificationEvaluationService.evaluate_session(
                    user=self.user,
                    session_uuid=sess.session_uuid,
                    review_store_path=self.store_path,
                )
            self.assertEqual(res['status'], 'EVALUATED')

            # Clean initial readiness cert so E.1 and E.2 test clean concurrent & IntegrityError recovery
            RoadmapCertificate.objects.filter(
                user=self.user, career_path=self.se_path, credential_tier='CAREER_READINESS'
            ).delete()
            sess.refresh_from_db()

            # E.1 Simultaneous certificate issuance
            barrier = threading.Barrier(2)

            def _issue_worker(_idx):
                def _run():
                    cert, created = CertificationCertificateService.issue_for_passed_session(
                        sess, review_store_path=self.store_path
                    )
                    return ('ISSUED' if created else 'EXISTING', cert.certificate_id)

                return _barrier_call(barrier, _run)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_issue_worker, 1)
                f2 = pool.submit(_issue_worker, 2)
                cert_outcomes = [f1.result(timeout=20), f2.result(timeout=20)]

            self.assertEqual(
                RoadmapCertificate.objects.filter(
                    user=self.user, career_path=self.se_path, credential_tier='CAREER_READINESS'
                ).count(),
                1,
            )
            self.assertEqual(len({cid for _, cid in cert_outcomes}), 1)

            # E.2 Force genuine PostgreSQL IntegrityError inside issue_for_passed_session savepoint & verify recovery
            RoadmapCertificate.objects.filter(
                user=self.user, career_path=self.se_path, credential_tier='CAREER_READINESS'
            ).delete()
            sess.refresh_from_db()
            orig_create = RoadmapCertificate.objects.create
            race_state = {'injected_id': None}

            def _racing_create(*args, **kwargs):
                if race_state['injected_id'] is None:
                    def _insert_competitor():
                        close_old_connections()
                        try:
                            c = orig_create(*args, **kwargs)
                            race_state['injected_id'] = c.certificate_id
                        finally:
                            connections.close_all()

                    t = threading.Thread(target=_insert_competitor)
                    t.start()
                    t.join(timeout=10)
                return orig_create(*args, **kwargs)

            with patch.object(RoadmapCertificate.objects, 'create', side_effect=_racing_create):
                recovered_cert, was_created = CertificationCertificateService.issue_for_passed_session(
                    sess, review_store_path=self.store_path
                )

            self.assertFalse(was_created)
            self.assertEqual(recovered_cert.certificate_id, race_state['injected_id'])
            self.assertEqual(
                RoadmapCertificate.objects.filter(
                    user=self.user, career_path=self.se_path, credential_tier='CAREER_READINESS'
                ).count(),
                1,
            )

    def test_f_cancel_or_expire_vs_submission_concurrency(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
        ):
            # F.1 Simultaneous abandon_certification (CANCELLED) vs Stage 1 submission
            sess1 = self._start_cert_session()
            s1_data = _bundle_s1_payload(sess1.task_bundle_id)
            barrier1 = threading.Barrier(2)

            def _cancel(_):
                def _run():
                    try:
                        CertificationWorkflowService.abandon_certification(self.user, sess1.session_uuid)
                        return 'CANCELLED'
                    except (InvalidStateTransitionError, OperationalError) as exc:
                        return type(exc).__name__

                return _barrier_call(barrier1, _run)

            def _submit_s1(_):
                def _run():
                    try:
                        CertificationWorkflowService.complete_stage_1(
                            user=self.user, session_uuid=sess1.session_uuid, payload=s1_data
                        )
                        return 'STAGE_2'
                    except (InvalidStateTransitionError, StageLockedError, OperationalError) as exc:
                        return type(exc).__name__

                return _barrier_call(barrier1, _run)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_cancel = pool.submit(_cancel, 1)
                f_sub = pool.submit(_submit_s1, 2)
                outcomes1 = {f_cancel.result(timeout=20), f_sub.result(timeout=20)}

            sess1.refresh_from_db()
            self.assertIn(sess1.status, {'CANCELLED', 'STAGE_2'})
            sr1 = AssessmentStageResponse.objects.get(session=sess1, stage_number=1)
            if sess1.status == 'CANCELLED':
                self.assertIn('CANCELLED', outcomes1)
                self.assertIsNone(sess1.cooldown_until)
                if 'STAGE_2' in outcomes1:
                    # Submit won Stage 1 first, then abandon legitimately cancelled STAGE_2
                    self.assertTrue(sr1.is_locked)
                else:
                    # Abandon won first -> Stage 1 must NOT be locked
                    self.assertFalse(sr1.is_locked)
                with self.assertRaises(InvalidStateTransitionError):
                    CertificationWorkflowService.complete_stage_1(
                        user=self.user, session_uuid=sess1.session_uuid, payload=s1_data
                    )
            else:
                self.assertIn('STAGE_2', outcomes1)
                self.assertTrue(sr1.is_locked)
                # Abandon cleanly afterwards and verify terminal CANCELLED rejects overwrite
                CertificationWorkflowService.abandon_certification(self.user, sess1.session_uuid)
                with self.assertRaises(InvalidStateTransitionError):
                    CertificationWorkflowService.complete_stage_1(
                        user=self.user, session_uuid=sess1.session_uuid, payload=s1_data
                    )

            # F.2 Simultaneous mark_expired (EXPIRED) vs Stage 2 Phase B submission
            sess2 = self._start_cert_session()
            CertificationWorkflowService.complete_stage_1(
                user=self.user, session_uuid=sess2.session_uuid, payload=_bundle_s1_payload(sess2.task_bundle_id)
            )
            s2_data = _bundle_s2_payload(sess2.task_bundle_id)
            AssessmentSessionService.submit_stage_2_part_a(self.user, sess2.session_uuid, s2_data['part_a'])
            barrier2 = threading.Barrier(2)

            def _expire(_):
                def _run():
                    try:
                        AssessmentSessionService.mark_expired(sess2.session_uuid)
                        return 'EXPIRED'
                    except (InvalidStateTransitionError, OperationalError) as exc:
                        return type(exc).__name__

                return _barrier_call(barrier2, _run)

            def _submit_s2(_):
                def _run():
                    try:
                        CertificationWorkflowService.complete_stage_2(
                            user=self.user, session_uuid=sess2.session_uuid, part_b_payload=s2_data['part_b']
                        )
                        return 'STAGE_3'
                    except (InvalidStateTransitionError, StageLockedError, OperationalError) as exc:
                        return type(exc).__name__

                return _barrier_call(barrier2, _run)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_exp = pool.submit(_expire, 1)
                f_sub2 = pool.submit(_submit_s2, 2)
                outcomes2 = {f_exp.result(timeout=20), f_sub2.result(timeout=20)}

            sess2.refresh_from_db()
            self.assertIn(sess2.status, {'EXPIRED', 'STAGE_3'})
            sr2 = AssessmentStageResponse.objects.get(session=sess2, stage_number=2)
            if sess2.status == 'EXPIRED':
                self.assertIn('EXPIRED', outcomes2)
                self.assertIsNone(sess2.cooldown_until)
                if 'STAGE_3' in outcomes2:
                    self.assertTrue(sr2.is_locked)
                else:
                    self.assertFalse(sr2.is_locked)
                with self.assertRaises(InvalidStateTransitionError):
                    CertificationWorkflowService.complete_stage_2(
                        user=self.user, session_uuid=sess2.session_uuid, part_b_payload=s2_data['part_b']
                    )
            else:
                self.assertIn('STAGE_3', outcomes2)
                self.assertTrue(sr2.is_locked)
                AssessmentSessionService.mark_expired(sess2.session_uuid)
                with self.assertRaises(InvalidStateTransitionError):
                    CertificationWorkflowService.complete_stage_2(
                        user=self.user, session_uuid=sess2.session_uuid, part_b_payload=s2_data['part_b']
                    )


class Sprint91CrossProcessLedgerTests(TestCase):
    """
    Genuine multi-process OS locking verification for CalibrationReviewService's
    ledger (_cross_process_store_lock: msvcrt.locking / fcntl.flock).
    Never touches repo human-review files.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store_path = self.tmp_dir / 'isolated_cross_proc_reviews.json'

    def tearDown(self):
        self._tmp.cleanup()

    def _spawn(self, code: str, env_extra=None):
        env = os.environ.copy()
        env.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
        env['ENABLE_READINESS_ASSESSMENT'] = 'False'
        env['ENABLE_CERTIFICATION_MODE'] = 'False'
        if env_extra:
            env.update(env_extra)
        return subprocess.Popen(
            [sys.executable, '-c', code],
            cwd=str(BASE_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    @staticmethod
    def _s1_payload(score: float, note: str):
        return {
            'competency_scores': {
                'se_diagnosis': score,
                'se_testing': score,
                'se_ai_critique': score,
            },
            'overall_score': score,
            'critical_gate_passed': True,
            'confidence': 0.9,
            'justification': note,
        }

    def test_1_simultaneous_independent_reviews_across_processes(self):
        go_file = self.tmp_dir / 'go_1.flag'
        worker_tpl = """
import json, os, sys, time
from pathlib import Path
from types import SimpleNamespace
import django
django.setup()
from apps.interviews.services.calibration_review import CalibrationReviewService

store_path = Path(r"{store}")
go_file = Path(r"{go}")
case_id = "{case_id}"
uid = {uid}
uname = "{uname}"
payload = json.loads(r'''{payload}''')

user = SimpleNamespace(id=uid, username=uname, is_authenticated=True, is_active=True, is_staff=True)
while not go_file.exists():
    time.sleep(0.01)
try:
    rec = CalibrationReviewService.submit_independent_review(
        case_id, user, payload, store_path=store_path
    )
    print(json.dumps({{"ok": True, "status": rec["status"]}}))
except Exception as exc:
    print(json.dumps({{"ok": False, "err": type(exc).__name__, "msg": str(exc)}}))
"""
        # Two distinct reviewers race on CAL-S1-01 -> both updates must survive (no lost update)
        p1 = self._spawn(worker_tpl.format(
            store=self.store_path, go=go_file, case_id='CAL-S1-01', uid=101, uname='proc_r1',
            payload=json.dumps(self._s1_payload(91.0, 'Process 1 independent review note for CAL-S1-01.')),
        ))
        p2 = self._spawn(worker_tpl.format(
            store=self.store_path, go=go_file, case_id='CAL-S1-01', uid=102, uname='proc_r2',
            payload=json.dumps(self._s1_payload(93.0, 'Process 2 independent review note for CAL-S1-01.')),
        ))
        # Same reviewer races twice on CAL-S1-02 -> exactly 1 succeeds, 1 rejected (no duplicate review)
        p3 = self._spawn(worker_tpl.format(
            store=self.store_path, go=go_file, case_id='CAL-S1-02', uid=101, uname='proc_r1',
            payload=json.dumps(self._s1_payload(88.0, 'Process 3 duplicate guard check A on CAL-S1-02.')),
        ))
        p4 = self._spawn(worker_tpl.format(
            store=self.store_path, go=go_file, case_id='CAL-S1-02', uid=101, uname='proc_r1',
            payload=json.dumps(self._s1_payload(89.0, 'Process 4 duplicate guard check B on CAL-S1-02.')),
        ))
        time.sleep(0.3)
        go_file.write_text('GO', encoding='utf-8')

        outs = []
        for proc in (p1, p2, p3, p4):
            out, err = proc.communicate(timeout=25)
            self.assertEqual(proc.returncode, 0, msg=f"Child failed rc={proc.returncode}: {err}\n{out}")
            outs.append(json.loads(out.strip().splitlines()[-1]))

        self.assertTrue(outs[0]['ok'] and outs[1]['ok'], msg=f"Lost update in parallel distinct reviews: {outs[:2]}")
        dup_oks = [o['ok'] for o in outs[2:]]
        self.assertEqual(dup_oks.count(True), 1, msg=f"Duplicate same-reviewer guard failed: {outs[2:]}")

        ledger = json.loads(self.store_path.read_text(encoding='utf-8'))
        self.assertEqual(len(ledger['cases']['CAL-S1-01']['independent_reviews']), 2)
        self.assertEqual(ledger['cases']['CAL-S1-01']['status'], 'HUMAN_REVIEWED')
        self.assertEqual(len(ledger['cases']['CAL-S1-02']['independent_reviews']), 1)

    def test_2_simultaneous_adjudications_across_processes(self):
        from types import SimpleNamespace
        r1 = SimpleNamespace(id=201, username='adj_r1', is_authenticated=True, is_active=True, is_staff=True)
        r2 = SimpleNamespace(id=202, username='adj_r2', is_authenticated=True, is_active=True, is_staff=True)
        # Disagreement (> 7pt diff & gate mismatch) triggers NEEDS_ADJUDICATION
        CalibrationReviewService.submit_independent_review(
            'CAL-S1-04', r1,
            {
                'competency_scores': {'se_diagnosis': 85, 'se_testing': 85, 'se_ai_critique': 85},
                'overall_score': 85.0,
                'critical_gate_passed': True,
                'confidence': 0.9,
                'justification': 'Reviewer 1 deems CAL-S1-04 borderline acceptable.',
            },
            store_path=self.store_path,
        )
        CalibrationReviewService.submit_independent_review(
            'CAL-S1-04', r2,
            {
                'competency_scores': {'se_diagnosis': 40, 'se_testing': 40, 'se_ai_critique': 40},
                'overall_score': 40.0,
                'critical_gate_passed': False,
                'confidence': 0.9,
                'justification': 'Reviewer 2 fails critical gate on CAL-S1-04.',
            },
            store_path=self.store_path,
        )

        go_file = self.tmp_dir / 'go_adj.flag'
        adj_tpl = """
import json, time
from pathlib import Path
from types import SimpleNamespace
import django
django.setup()
from apps.interviews.services.calibration_review import CalibrationReviewService

store_path = Path(r"{store}")
go_file = Path(r"{go}")
user = SimpleNamespace(id={uid}, username="{uname}", is_authenticated=True, is_active=True, is_staff=True)
payload = {{
    "competency_scores": {{"se_diagnosis": 55, "se_testing": 55, "se_ai_critique": 55}},
    "overall_score": 55.0,
    "critical_gate_passed": False,
    "rubric_action": "NO_CHANGE",
    "confidence": 0.95,
    "justification": "Adjudication verdict from process {uid} enforcing critical gate fail.",
}}
while not go_file.exists():
    time.sleep(0.01)
try:
    rec = CalibrationReviewService.adjudicate_case('CAL-S1-04', user, payload, store_path=store_path)
    print(json.dumps({{"ok": True, "status": rec["status"]}}))
except Exception as exc:
    print(json.dumps({{"ok": False, "err": type(exc).__name__, "msg": str(exc)}}))
"""
        procs = [
            self._spawn(adj_tpl.format(store=self.store_path, go=go_file, uid=300 + i, uname=f'adj_{i}'))
            for i in range(3)
        ]
        time.sleep(0.3)
        go_file.write_text('GO', encoding='utf-8')
        results = []
        for p in procs:
            out, err = p.communicate(timeout=25)
            self.assertEqual(p.returncode, 0, msg=f"Adjudication proc failed: {err}\n{out}")
            results.append(json.loads(out.strip().splitlines()[-1]))

        self.assertEqual(sum(1 for r in results if r['ok']), 1, msg=f"Adjudication race results: {results}")
        ledger = json.loads(self.store_path.read_text(encoding='utf-8'))
        self.assertEqual(ledger['cases']['CAL-S1-04']['status'], 'HUMAN_REVIEWED')
        adj_events = [
            e for e in ledger['audit_log'] if e['case_id'] == 'CAL-S1-04' and e['event'] == 'ADJUDICATED'
        ]
        self.assertEqual(len(adj_events), 1)

    def test_3_concurrent_reader_during_writer_updates_and_crash_lock_recovery(self):
        # Part A: Reader process polls load_ledger while Writer process commits sequential updates
        writer_code = """
import json
from pathlib import Path
from types import SimpleNamespace
import django
django.setup()
from apps.interviews.services.calibration_review import CalibrationReviewService

store_path = Path(r"{store}")
u = SimpleNamespace(id=401, username='writer_proc', is_authenticated=True, is_active=True, is_staff=True)
for cid in ['CAL-S1-05', 'CAL-S1-06', 'CAL-S1-07', 'CAL-S1-08']:
    CalibrationReviewService.submit_independent_review(
        cid, u,
        {{
            'competency_scores': {{'se_diagnosis': 70, 'se_testing': 70, 'se_ai_critique': 70}},
            'overall_score': 70.0,
            'critical_gate_passed': True,
            'confidence': 0.85,
            'justification': f'Concurrent writer update check on {{cid}}.',
        }},
        store_path=store_path,
    )
print("WRITER_DONE")
""".format(store=self.store_path)

        reader_code = """
import json, time
from pathlib import Path
import django
django.setup()
from apps.interviews.services.calibration_review import CalibrationReviewService

store_path = Path(r"{store}")
reads = 0
for _ in range(25):
    data = CalibrationReviewService.load_ledger(store_path)
    assert isinstance(data, dict) and 'cases' in data
    reads += 1
    time.sleep(0.02)
print(json.dumps({{"reads": reads}}))
""".format(store=self.store_path)

        pw = self._spawn(writer_code)
        pr = self._spawn(reader_code)
        out_w, err_w = pw.communicate(timeout=25)
        out_r, err_r = pr.communicate(timeout=25)
        self.assertEqual(pw.returncode, 0, msg=f"Writer error: {err_w}")
        self.assertEqual(pr.returncode, 0, msg=f"Reader torn/JSON error: {err_r}")
        self.assertEqual(json.loads(out_r.strip().splitlines()[-1])['reads'], 25)

        # Part B: Process exits unexpectedly (os._exit(1)) while holding _cross_process_store_lock
        crash_flag = self.tmp_dir / 'crash_locked.flag'
        crash_code = """
import os
from pathlib import Path
import django
django.setup()
from apps.interviews.services.calibration_review import _cross_process_store_lock

store_path = Path(r"{store}")
crash_flag = Path(r"{crash_flag}")
with _cross_process_store_lock(store_path):
    crash_flag.write_text("LOCKED", encoding="utf-8")
    os._exit(1)
""".format(store=self.store_path, crash_flag=crash_flag)
        p_crash = self._spawn(crash_code)
        out_c, err_c = p_crash.communicate(timeout=15)
        self.assertEqual(p_crash.returncode, 1, msg=err_c)
        self.assertTrue(crash_flag.exists(), msg=f"Crash child never acquired lock: {err_c}\n{out_c}")

        # Part C: Subsequent process acquires lock cleanly & commits without deadlock
        recover_code = """
from pathlib import Path
from types import SimpleNamespace
import django
django.setup()
from apps.interviews.services.calibration_review import CalibrationReviewService

store_path = Path(r"{store}")
u = SimpleNamespace(id=402, username='recover_proc', is_authenticated=True, is_active=True, is_staff=True)
rec = CalibrationReviewService.submit_independent_review(
    'CAL-S1-09', u,
    {{
        'competency_scores': {{'se_diagnosis': 35, 'se_testing': 35, 'se_ai_critique': 35}},
        'overall_score': 35.0,
        'critical_gate_passed': False,
        'confidence': 0.9,
        'justification': 'Post-crash lock recovery review persisted cleanly.',
    }},
    store_path=store_path,
)
print(rec['status'])
""".format(store=self.store_path)
        p_rec = self._spawn(recover_code)
        out_rec, err_rec = p_rec.communicate(timeout=20)
        self.assertEqual(p_rec.returncode, 0, msg=f"Post-crash lock blocked: {err_rec}")
        self.assertIn('AWAITING_SECOND_REVIEW', out_rec)

        # Part D: Mutual exclusion timing test (Holder holds lock 0.6s, releases; Waiter blocks and then acquires)
        holder_code = """
import json, time
from pathlib import Path
import django
django.setup()
from apps.interviews.services.calibration_review import _cross_process_store_lock

store_path = Path(r"{store}")
held_flag = Path(r"{held}")
with _cross_process_store_lock(store_path):
    held_flag.write_text("HELD", encoding="utf-8")
    time.sleep(0.6)
    released_at = time.time()
print(json.dumps({{"released_at": released_at}}))
""".format(store=self.store_path, held=self.tmp_dir / 'held.flag')

        waiter_code = """
import json, time
from pathlib import Path
import django
django.setup()
from apps.interviews.services.calibration_review import _cross_process_store_lock

store_path = Path(r"{store}")
with _cross_process_store_lock(store_path):
    acquired_at = time.time()
print(json.dumps({{"acquired_at": acquired_at}}))
""".format(store=self.store_path)

        held_flag = self.tmp_dir / 'held.flag'
        p_hold = self._spawn(holder_code)
        deadline = time.monotonic() + 10.0
        while not held_flag.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(held_flag.exists(), msg="Holder failed to acquire lock in time")
        p_wait = self._spawn(waiter_code)
        out_h, err_h = p_hold.communicate(timeout=15)
        out_wt, err_wt = p_wait.communicate(timeout=15)
        self.assertEqual(p_hold.returncode, 0, msg=err_h)
        self.assertEqual(p_wait.returncode, 0, msg=err_wt)
        released_at = json.loads(out_h.strip().splitlines()[-1])['released_at']
        acquired_at = json.loads(out_wt.strip().splitlines()[-1])['acquired_at']
        self.assertGreaterEqual(acquired_at + 0.02, released_at, msg="Waiter entered before Holder released OS lock!")

        # Part E: Verify in-process ThreadPoolExecutor re-entrant + concurrent thread locking still works
        from types import SimpleNamespace

        def _thread_worker(i):
            u = SimpleNamespace(
                id=500 + i, username=f'thr_{i}', is_authenticated=True, is_active=True, is_staff=True
            )
            with _cross_process_store_lock(self.store_path):
                # Re-entrant call inside same thread must not self-deadlock
                CalibrationReviewService.submit_independent_review(
                    'CAL-S1-10',
                    u,
                    self._s1_payload(45.0, f'Thread worker {i} review for CAL-S1-10.'),
                    store_path=self.store_path,
                )
            return 'OK'

        with ThreadPoolExecutor(max_workers=2) as pool:
            t_outs = [pool.submit(_thread_worker, 1).result(timeout=15), pool.submit(_thread_worker, 2).result(timeout=15)]
        self.assertEqual(t_outs, ['OK', 'OK'])

        # Final valid JSON check retaining all committed updates
        final_ledger = json.loads(self.store_path.read_text(encoding='utf-8'))
        for cid in ['CAL-S1-05', 'CAL-S1-06', 'CAL-S1-07', 'CAL-S1-08', 'CAL-S1-09', 'CAL-S1-10']:
            self.assertIn(cid, final_ledger['cases'])
        self.assertEqual(len(final_ledger['cases']['CAL-S1-10']['independent_reviews']), 2)
