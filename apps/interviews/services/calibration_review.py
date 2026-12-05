"""
Blind Dual-Reviewer & Adjudication Service for Human Golden-Set Calibration.

Strictly isolated from candidate AssessmentSessions, Practice History, AI practice
quotas, and certificate issuance. Enforces anti-anchoring (hides automated evaluator
scores and peer ratings prior to independent submission), detects material inter-rater
disagreements instead of silently averaging, and records an append-only audit log.
"""

from contextlib import contextmanager
import errno
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone

from apps.interviews.services.blueprint_loader import BlueprintRegistryService


CALIBRATION_DIR = Path(__file__).resolve().parent.parent / 'calibration'
DEFAULT_DATASET_PATH = CALIBRATION_DIR / 'se_calibration_2026_1.json'
DEFAULT_REVIEW_STORE_PATH = CALIBRATION_DIR / 'se_human_reviews_2026_1.json'

MATERIAL_OVERALL_DIFF_THRESHOLD = 7.0
MATERIAL_COMPETENCY_DIFF_THRESHOLD = 15.0
TOLERANCE_POINTS = 7.0
TARGET_AGREEMENT_PCT = 90.0
TARGET_GOLDEN_SET_COUNT = 25

VALID_RUBRIC_ACTIONS = {
    'NO_CHANGE',
    'EXPAND_ALTERNATIVE_CLUSTER',
    'REFINE_RUBRIC_RULE',
    'FIX_EVALUATOR_DEFECT',
}

_STORE_LOCK = threading.RLock()
_LOCAL_LOCK_DEPTH = threading.local()


@contextmanager
def _cross_process_store_lock(target_path: Path, timeout_seconds: float = 30.0):
    """Coordinates file access safely across threads (re-entrant) and OS processes."""
    lock_path = Path(str(target_path) + '.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _STORE_LOCK:
        depths = getattr(_LOCAL_LOCK_DEPTH, 'counts', None)
        if depths is None:
            depths = {}
            _LOCAL_LOCK_DEPTH.counts = depths
        key = str(lock_path.resolve())
        current_depth = depths.get(key, 0)
        depths[key] = current_depth + 1
        fh = None
        locked = False
        try:
            if current_depth == 0:
                fh = open(lock_path, 'a+b')
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    try:
                        fh.write(b'\x00')
                        fh.flush()
                    except OSError:
                        pass
                deadline = time.monotonic() + float(timeout_seconds)
                retryable = {
                    getattr(errno, name)
                    for name in ('EACCES', 'EAGAIN', 'EWOULDBLOCK', 'EDEADLK')
                    if hasattr(errno, name)
                }
                while True:
                    try:
                        if os.name == 'nt':
                            import msvcrt
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        locked = True
                        break
                    except OSError as exc:
                        if exc.errno not in retryable and getattr(exc, 'winerror', None) not in {33, 36}:
                            raise
                        if time.monotonic() >= deadline:
                            raise TimeoutError(
                                f"Timed out waiting for cross-process lock on '{lock_path}'."
                            ) from exc
                        time.sleep(0.01)
            yield
        finally:
            depths[key] = max(0, depths.get(key, 1) - 1)
            if fh is not None:
                if locked:
                    try:
                        if os.name == 'nt':
                            import msvcrt
                            fh.seek(0)
                            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                fh.close()


class CalibrationReviewService:
    """Manages blind independent human reviews, disagreement flagging, and adjudication."""

    @classmethod
    def get_store_path(cls, store_path: Optional[Path] = None) -> Path:
        if store_path is not None:
            return Path(store_path)
        configured = getattr(settings, 'CALIBRATION_REVIEW_STORE_PATH', None)
        if configured:
            return Path(configured)
        return DEFAULT_REVIEW_STORE_PATH

    @classmethod
    def _empty_ledger(cls) -> Dict[str, Any]:
        return {
            'schema_version': '1.0',
            'calibration_version': 'se-cal-2026.1',
            'cases': {},
            'audit_log': [],
        }

    @classmethod
    def load_ledger(cls, store_path: Optional[Path] = None) -> Dict[str, Any]:
        path = cls.get_store_path(store_path)
        with _cross_process_store_lock(path):
            if not path.exists():
                return cls._empty_ledger()
            data = json.loads(path.read_text(encoding='utf-8'))
            data.setdefault('schema_version', '1.0')
            data.setdefault('calibration_version', 'se-cal-2026.1')
            data.setdefault('cases', {})
            data.setdefault('audit_log', [])
            return data

    @classmethod
    def _save_ledger(cls, ledger: Dict[str, Any], store_path: Optional[Path] = None) -> None:
        path = cls.get_store_path(store_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with _cross_process_store_lock(path):
            fd, tmp_name = tempfile.mkstemp(
                prefix='.review_ledger_',
                suffix='.tmp',
                dir=str(path.parent),
            )
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    json.dump(ledger, fh, indent=2)
                os.replace(tmp_name, str(path))
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise

    @classmethod
    def require_internal_reviewer(cls, user) -> None:
        if not user or not getattr(user, 'is_authenticated', False):
            raise PermissionDenied("Authentication is required for internal calibration review.")
        if not (getattr(user, 'is_active', False) and getattr(user, 'is_staff', False)):
            raise PermissionDenied("Internal staff permissions are required for calibration review.")

    @classmethod
    def load_dataset(cls, dataset_path: Optional[Path] = None) -> Dict[str, Any]:
        target = Path(dataset_path) if dataset_path else DEFAULT_DATASET_PATH
        return json.loads(target.read_text(encoding='utf-8'))

    @classmethod
    def get_case_competency_weights(
        cls,
        case: Dict[str, Any],
        spec: Dict[str, Any],
    ) -> Dict[str, float]:
        bundle = BlueprintRegistryService.get_bundle_by_id(spec, case['bundle_id'])
        stage = int(case['stage'])
        if stage == 1:
            weights = (bundle.get('stage_1') or {}).get('competency_weights') or {
                'se_diagnosis': 0.50,
                'se_testing': 0.25,
                'se_ai_critique': 0.25,
            }
        elif stage == 2:
            weights = ((bundle.get('stage_2') or {}).get('grading_meta') or {}).get('competency_weights') or {
                'se_architecture': 0.40,
                'se_ownership': 0.30,
                'se_testing': 0.30,
            }
        else:
            weights = ((bundle.get('stage_3') or {}).get('grading_meta') or {}).get('competency_weights') or {
                'se_ownership': 0.35,
                'se_architecture': 0.30,
                'se_testing': 0.20,
                'se_diagnosis': 0.15,
            }
        return {str(k): float(v) for k, v in weights.items()}

    @classmethod
    def get_blind_case_context(
        cls,
        case_id: str,
        reviewer_user,
        *,
        dataset_path: Optional[Path] = None,
        store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        Returns sanitized task + candidate response + rubric anchors for blind human review.
        Never exposes automated evaluator scores, expected_* benchmark ranges, or other
        reviewers' ratings prior to the reviewer submitting their own independent review.
        """
        cls.require_internal_reviewer(reviewer_user)
        ds = cls.load_dataset(dataset_path)
        case = next((c for c in ds['cases'] if c['case_id'] == case_id), None)
        if not case:
            raise ValidationError(f"Calibration case '{case_id}' not found.")

        spec = BlueprintRegistryService.get_active_spec_for_role(ds['role_slug'])
        bundle = BlueprintRegistryService.get_bundle_by_id(spec, case['bundle_id'])
        snapshot = BlueprintRegistryService.build_stage_snapshot(bundle, int(case['stage']))
        weights = cls.get_case_competency_weights(case, spec)

        comp_defs = {c['code']: c for c in spec.get('competency_definitions', [])}
        rubric_cards = []
        for code, w in weights.items():
            cdef = comp_defs.get(code, {})
            rubric_cards.append({
                'code': code,
                'name': cdef.get('name', code),
                'weight': w,
                'is_critical': bool(cdef.get('is_critical')),
                'critical_floor': cdef.get('critical_floor'),
                'rubric_bands': cdef.get('rubric_bands', {}),
            })

        ledger = cls.load_ledger(store_path)
        case_record = ledger['cases'].get(case_id) or {
            'status': 'PROVISIONAL',
            'independent_reviews': [],
            'disagreement_details': None,
            'adjudication': None,
        }

        already_reviewed_by_user = any(
            int(r['reviewer_user_id']) == int(reviewer_user.id)
            for r in case_record.get('independent_reviews', [])
        )
        my_review = next(
            (r for r in case_record.get('independent_reviews', []) if int(r['reviewer_user_id']) == int(reviewer_user.id)),
            None,
        )

        # Strict blind isolation: do NOT return automated scores, expected ranges, or peer ratings
        # if the current reviewer hasn't submitted yet.
        can_view_peer_or_comparison = already_reviewed_by_user and case_record.get('status') in {
            'NEEDS_ADJUDICATION',
            'HUMAN_REVIEWED',
        }

        return {
            'case': {
                'case_id': case['case_id'],
                'title': case['title'],
                'stage': int(case['stage']),
                'bundle_id': case['bundle_id'],
                'category': case.get('category'),
                'difficulty_tier': case.get('difficulty_tier', 'STANDARD'),
                'rubric_version': case.get('rubric_version', spec.get('version')),
                'candidate_response': case['candidate_response'],
            },
            'task_snapshot': snapshot,
            'rubric_cards': rubric_cards,
            'competency_weights': weights,
            'review_state': {
                'status': case_record.get('status', 'PROVISIONAL'),
                'review_count': len(case_record.get('independent_reviews', [])),
                'already_reviewed_by_user': already_reviewed_by_user,
                'my_review': my_review,
                'can_view_comparison': can_view_peer_or_comparison,
                'final_human_reference': case_record.get('final_human_reference') if can_view_peer_or_comparison else None,
            },
        }

    @classmethod
    def _validate_scores_payload(
        cls,
        payload: Dict[str, Any],
        weights: Dict[str, float],
        *,
        allow_null_outage: bool = False,
    ) -> Dict[str, Any]:
        is_outage = bool(payload.get('is_outage_case')) and allow_null_outage
        justification = str(payload.get('justification') or '').strip()
        if len(justification) < 15:
            raise ValidationError("Provide a substantive justification (at least 15 characters).")

        try:
            confidence = float(payload.get('confidence', 0.8))
        except (TypeError, ValueError):
            raise ValidationError("Confidence must be a numeric value between 0.0 and 1.0.")
        if not (0.0 <= confidence <= 1.0):
            raise ValidationError("Confidence must be between 0.0 and 1.0.")

        accepted_alternative = bool(payload.get('accepted_alternative', False))
        alternative_notes = str(payload.get('alternative_notes') or '').strip()
        if accepted_alternative and len(alternative_notes) < 10:
            raise ValidationError("Provide a technical note (>= 10 chars) describing the accepted alternative engineering design.")

        if is_outage:
            return {
                'competency_scores': {},
                'overall_score': None,
                'critical_gate_passed': None,
                'accepted_alternative': accepted_alternative,
                'alternative_notes': alternative_notes,
                'confidence': round(confidence, 2),
                'justification': justification,
            }

        raw_comp = payload.get('competency_scores') or {}
        cleaned_comp: Dict[str, float] = {}
        for code in weights:
            if code not in raw_comp:
                raise ValidationError(f"Missing competency score for '{code}'.")
            try:
                val = float(raw_comp[code])
            except (TypeError, ValueError):
                raise ValidationError(f"Invalid score for competency '{code}'.")
            if not (0.0 <= val <= 100.0):
                raise ValidationError(f"Competency '{code}' score must be between 0 and 100.")
            cleaned_comp[code] = round(val, 2)

        raw_overall = payload.get('overall_score')
        if raw_overall in (None, ''):
            computed_overall = round(sum(weights[c] * cleaned_comp[c] for c in weights), 2)
        else:
            try:
                computed_overall = round(float(raw_overall), 2)
            except (TypeError, ValueError):
                raise ValidationError("Overall score must be numeric between 0 and 100.")
        if not (0.0 <= computed_overall <= 100.0):
            raise ValidationError("Overall score must be between 0 and 100.")

        raw_gate = payload.get('critical_gate_passed')
        if isinstance(raw_gate, str):
            raw_gate = raw_gate.strip().lower() in {'true', '1', 'yes', 'pass', 'passed'}
        elif raw_gate is None:
            raise ValidationError("Critical gate judgment (pass/fail) is required.")
        else:
            raw_gate = bool(raw_gate)

        return {
            'competency_scores': cleaned_comp,
            'overall_score': computed_overall,
            'critical_gate_passed': raw_gate,
            'accepted_alternative': accepted_alternative,
            'alternative_notes': alternative_notes,
            'confidence': round(confidence, 2),
            'justification': justification,
        }

    @classmethod
    def _evaluate_disagreement(
        cls,
        r1: Dict[str, Any],
        r2: Dict[str, Any],
    ) -> Dict[str, Any]:
        s1 = r1.get('overall_score')
        s2 = r2.get('overall_score')
        overall_diff = round(abs(float(s1) - float(s2)), 2) if (s1 is not None and s2 is not None) else 0.0
        gate_mismatch = r1.get('critical_gate_passed') != r2.get('critical_gate_passed')

        comp_diffs: Dict[str, float] = {}
        for code, val1 in (r1.get('competency_scores') or {}).items():
            if code in (r2.get('competency_scores') or {}):
                comp_diffs[code] = round(abs(float(val1) - float(r2['competency_scores'][code])), 2)
        max_comp_diff = max(comp_diffs.values()) if comp_diffs else 0.0

        has_material_disagreement = (
            overall_diff > MATERIAL_OVERALL_DIFF_THRESHOLD
            or gate_mismatch
            or max_comp_diff > MATERIAL_COMPETENCY_DIFF_THRESHOLD
        )
        reasons = []
        if overall_diff > MATERIAL_OVERALL_DIFF_THRESHOLD:
            reasons.append(f"Overall score delta {overall_diff:.2f} exceeds {MATERIAL_OVERALL_DIFF_THRESHOLD:.1f}pt tolerance")
        if gate_mismatch:
            reasons.append("Critical gate disagreement (PASS vs FAIL)")
        if max_comp_diff > MATERIAL_COMPETENCY_DIFF_THRESHOLD:
            reasons.append(f"Max competency delta {max_comp_diff:.2f} exceeds {MATERIAL_COMPETENCY_DIFF_THRESHOLD:.1f}pt cap")

        return {
            'has_material_disagreement': has_material_disagreement,
            'overall_diff': overall_diff,
            'gate_mismatch': gate_mismatch,
            'competency_diffs': comp_diffs,
            'max_competency_diff': max_comp_diff,
            'reasons': reasons,
        }

    @classmethod
    def submit_independent_review(
        cls,
        case_id: str,
        reviewer_user,
        payload: Dict[str, Any],
        *,
        dataset_path: Optional[Path] = None,
        store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Records an independent blind review from an authenticated staff reviewer."""
        cls.require_internal_reviewer(reviewer_user)
        ds = cls.load_dataset(dataset_path)
        case = next((c for c in ds['cases'] if c['case_id'] == case_id), None)
        if not case:
            raise ValidationError(f"Calibration case '{case_id}' not found.")

        spec = BlueprintRegistryService.get_active_spec_for_role(ds['role_slug'])
        weights = cls.get_case_competency_weights(case, spec)
        allow_null = bool((case.get('candidate_response') or {}).get('simulate_outage'))
        cleaned = cls._validate_scores_payload(payload, weights, allow_null_outage=allow_null)

        with _cross_process_store_lock(cls.get_store_path(store_path)):
            ledger = cls.load_ledger(store_path)
            rec = ledger['cases'].setdefault(case_id, {
                'case_id': case_id,
                'status': 'PROVISIONAL',
                'independent_reviews': [],
                'disagreement_details': None,
                'adjudication': None,
                'final_human_reference': None,
            })

            reviews = rec['independent_reviews']
            if any(int(r['reviewer_user_id']) == int(reviewer_user.id) for r in reviews):
                raise ValidationError("You have already submitted an independent review for this case.")
            if len(reviews) >= 2:
                raise ValidationError("Two independent reviews have already been recorded for this case.")

            now_iso = timezone.now().isoformat()
            entry = {
                'reviewer_user_id': int(reviewer_user.id),
                'reviewer_username': reviewer_user.username,
                'submitted_at': now_iso,
                **cleaned,
            }
            reviews.append(entry)
            ledger['audit_log'].append({
                'timestamp': now_iso,
                'event': 'REVIEW_SUBMITTED',
                'case_id': case_id,
                'actor_user_id': int(reviewer_user.id),
                'actor_username': reviewer_user.username,
                'overall_score': entry['overall_score'],
                'critical_gate_passed': entry['critical_gate_passed'],
            })

            if len(reviews) == 1:
                rec['status'] = 'AWAITING_SECOND_REVIEW'
            else:
                r1, r2 = reviews[0], reviews[1]
                dis = cls._evaluate_disagreement(r1, r2)
                rec['disagreement_details'] = dis
                if dis['has_material_disagreement']:
                    # Never silently average material disagreements
                    rec['status'] = 'NEEDS_ADJUDICATION'
                    rec['final_human_reference'] = None
                    ledger['audit_log'].append({
                        'timestamp': now_iso,
                        'event': 'DISAGREEMENT_FLAGGED',
                        'case_id': case_id,
                        'actor_user_id': int(reviewer_user.id),
                        'actor_username': reviewer_user.username,
                        'reasons': dis['reasons'],
                    })
                else:
                    merged_comp = {}
                    for code in weights:
                        if code in r1['competency_scores'] and code in r2['competency_scores']:
                            merged_comp[code] = round(
                                (float(r1['competency_scores'][code]) + float(r2['competency_scores'][code])) / 2.0,
                                2,
                            )
                    if r1['overall_score'] is not None and r2['overall_score'] is not None:
                        merged_overall = round((float(r1['overall_score']) + float(r2['overall_score'])) / 2.0, 2)
                    else:
                        merged_overall = None

                    rec['status'] = 'HUMAN_REVIEWED'
                    rec['final_human_reference'] = {
                        'source': 'DUAL_REVIEW_CONSENSUS',
                        'finalized_at': now_iso,
                        'overall_score': merged_overall,
                        'competency_scores': merged_comp,
                        'critical_gate_passed': r1['critical_gate_passed'],
                        'accepted_alternative': bool(r1['accepted_alternative'] or r2['accepted_alternative']),
                        'alternative_notes': "; ".join(
                            n for n in [r1.get('alternative_notes', ''), r2.get('alternative_notes', '')] if n
                        ),
                    }
                    ledger['audit_log'].append({
                        'timestamp': now_iso,
                        'event': 'CONSENSUS_FINALIZED',
                        'case_id': case_id,
                        'actor_user_id': int(reviewer_user.id),
                        'actor_username': reviewer_user.username,
                        'final_overall_score': merged_overall,
                        'final_critical_gate_passed': r1['critical_gate_passed'],
                    })

            cls._save_ledger(ledger, store_path)
            return rec

    @classmethod
    def adjudicate_case(
        cls,
        case_id: str,
        adjudicator_user,
        payload: Dict[str, Any],
        *,
        dataset_path: Optional[Path] = None,
        store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Resolves a flagged disagreement cleanly with explicit justification."""
        cls.require_internal_reviewer(adjudicator_user)
        ds = cls.load_dataset(dataset_path)
        case = next((c for c in ds['cases'] if c['case_id'] == case_id), None)
        if not case:
            raise ValidationError(f"Calibration case '{case_id}' not found.")

        spec = BlueprintRegistryService.get_active_spec_for_role(ds['role_slug'])
        weights = cls.get_case_competency_weights(case, spec)
        allow_null = bool((case.get('candidate_response') or {}).get('simulate_outage'))
        cleaned = cls._validate_scores_payload(payload, weights, allow_null_outage=allow_null)

        rubric_action = str(payload.get('rubric_action') or 'NO_CHANGE').strip().upper()
        if rubric_action not in VALID_RUBRIC_ACTIONS:
            raise ValidationError(f"Invalid rubric action '{rubric_action}'.")

        with _cross_process_store_lock(cls.get_store_path(store_path)):
            ledger = cls.load_ledger(store_path)
            rec = ledger['cases'].get(case_id)
            if not rec or len(rec.get('independent_reviews', [])) < 2:
                raise ValidationError("Adjudication requires 2 independent reviews first.")
            if rec.get('adjudication') is not None or rec.get('status') == 'HUMAN_REVIEWED':
                raise ValidationError("Case has already been adjudicated or finalized.")

            prior_reviewer_ids = {int(r['reviewer_user_id']) for r in rec['independent_reviews']}
            now_iso = timezone.now().isoformat()
            adjudication = {
                'adjudicator_user_id': int(adjudicator_user.id),
                'adjudicator_username': adjudicator_user.username,
                'is_third_reviewer': int(adjudicator_user.id) not in prior_reviewer_ids,
                'adjudicated_at': now_iso,
                'rubric_action': rubric_action,
                **cleaned,
            }
            rec['adjudication'] = adjudication
            rec['status'] = 'HUMAN_REVIEWED'
            rec['final_human_reference'] = {
                'source': 'ADJUDICATED',
                'finalized_at': now_iso,
                'overall_score': cleaned['overall_score'],
                'competency_scores': cleaned['competency_scores'],
                'critical_gate_passed': cleaned['critical_gate_passed'],
                'accepted_alternative': cleaned['accepted_alternative'],
                'alternative_notes': cleaned['alternative_notes'],
            }
            ledger['audit_log'].append({
                'timestamp': now_iso,
                'event': 'ADJUDICATED',
                'case_id': case_id,
                'actor_user_id': int(adjudicator_user.id),
                'actor_username': adjudicator_user.username,
                'final_overall_score': cleaned['overall_score'],
                'final_critical_gate_passed': cleaned['critical_gate_passed'],
                'rubric_action': rubric_action,
            })

            cls._save_ledger(ledger, store_path)
            return rec

    @classmethod
    def compute_agreement_metrics(
        cls,
        suite_report: Dict[str, Any],
        *,
        store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        Computes reproducible human-vs-evaluator AND inter-rater agreement metrics
        strictly over finalized HUMAN_REVIEWED fixtures (never blending PROVISIONAL cases).
        """
        ledger = cls.load_ledger(store_path)
        case_records = ledger.get('cases', {})
        results_by_id = {r['case_id']: r for r in suite_report.get('case_results', [])}

        status_counts = {
            'PROVISIONAL': 0,
            'AWAITING_SECOND_REVIEW': 0,
            'NEEDS_ADJUDICATION': 0,
            'HUMAN_REVIEWED': 0,
        }

        overall_abs_errors: List[float] = []
        within_tolerance_count = 0
        comp_errors: Dict[str, List[float]] = {}
        confusion = {'tp': 0, 'tn': 0, 'fp': 0, 'fn': 0}
        gate_total = 0
        gate_matches = 0
        outliers: List[Dict[str, Any]] = []
        alt_reviews: List[Dict[str, Any]] = []

        # Inter-rater (Reviewer 1 vs Reviewer 2 across all dual-reviewed cases)
        inter_rater_abs_diffs: List[float] = []
        inter_rater_within_tol = 0
        inter_rater_gate_matches = 0
        inter_rater_gate_total = 0
        disagreements_flagged = 0

        for cid, row in results_by_id.items():
            rec = case_records.get(cid) or {}
            status = rec.get('status') or row.get('review_status', 'PROVISIONAL')
            status_counts[status] = status_counts.get(status, 0) + 1

            reviews = rec.get('independent_reviews') or []
            if len(reviews) == 2:
                r1, r2 = reviews[0], reviews[1]
                dis = rec.get('disagreement_details') or cls._evaluate_disagreement(r1, r2)
                if dis.get('has_material_disagreement'):
                    disagreements_flagged += 1
                if r1.get('overall_score') is not None and r2.get('overall_score') is not None:
                    diff = abs(float(r1['overall_score']) - float(r2['overall_score']))
                    inter_rater_abs_diffs.append(diff)
                    if diff <= TOLERANCE_POINTS:
                        inter_rater_within_tol += 1
                if r1.get('critical_gate_passed') is not None and r2.get('critical_gate_passed') is not None:
                    inter_rater_gate_total += 1
                    if bool(r1['critical_gate_passed']) == bool(r2['critical_gate_passed']):
                        inter_rater_gate_matches += 1

            if status != 'HUMAN_REVIEWED' or not rec.get('final_human_reference'):
                continue

            href = rec['final_human_reference']
            h_overall = href.get('overall_score')
            a_overall = row.get('observed_score')
            h_gate = href.get('critical_gate_passed')
            a_gate = row.get('observed_gate')

            score_diff = None
            if h_overall is not None and a_overall is not None:
                score_diff = round(abs(float(a_overall) - float(h_overall)), 2)
                overall_abs_errors.append(score_diff)
                if score_diff <= TOLERANCE_POINTS:
                    within_tolerance_count += 1

            for comp_code, h_val in (href.get('competency_scores') or {}).items():
                a_val = (row.get('competency_scores') or {}).get(comp_code)
                if h_val is not None and a_val is not None:
                    comp_errors.setdefault(comp_code, []).append(abs(float(a_val) - float(h_val)))

            gate_mismatch_kind = None
            if h_gate is not None and a_gate is not None:
                gate_total += 1
                if bool(a_gate) == bool(h_gate):
                    gate_matches += 1
                if a_gate and h_gate:
                    confusion['tp'] += 1
                elif (not a_gate) and (not h_gate):
                    confusion['tn'] += 1
                elif a_gate and (not h_gate):
                    confusion['fp'] += 1
                    gate_mismatch_kind = 'FALSE_PASS'
                else:
                    confusion['fn'] += 1
                    gate_mismatch_kind = 'FALSE_FAIL'

            if (score_diff is not None and score_diff > TOLERANCE_POINTS) or gate_mismatch_kind:
                outliers.append({
                    'case_id': cid,
                    'stage': row['stage'],
                    'title': row['title'],
                    'auto_score': a_overall,
                    'human_score': h_overall,
                    'abs_diff': score_diff,
                    'auto_gate': a_gate,
                    'human_gate': h_gate,
                    'mismatch_kind': gate_mismatch_kind or 'SCORE_OUT_OF_TOLERANCE',
                })

            if href.get('accepted_alternative'):
                alt_reviews.append({
                    'case_id': cid,
                    'stage': row['stage'],
                    'title': row['title'],
                    'auto_score': a_overall,
                    'human_score': h_overall,
                    'auto_gate': a_gate,
                    'human_gate': h_gate,
                    'alternative_notes': href.get('alternative_notes', ''),
                    'aligned': (score_diff is None or score_diff <= TOLERANCE_POINTS) and not gate_mismatch_kind,
                })

        n_human_scored = len(overall_abs_errors)
        n_human_total = status_counts['HUMAN_REVIEWED']
        overall_mae = round(sum(overall_abs_errors) / n_human_scored, 2) if n_human_scored else None
        agreement_pct = round((within_tolerance_count / n_human_scored) * 100.0, 2) if n_human_scored else None
        gate_agreement_pct = round((gate_matches / gate_total) * 100.0, 2) if gate_total else None

        per_competency = {}
        for comp_code, errs in sorted(comp_errors.items()):
            n_c = len(errs)
            per_competency[comp_code] = {
                'n': n_c,
                'mae': round(sum(errs) / n_c, 2),
                'within_7_pct': round((sum(1 for e in errs if e <= 7.0) / n_c) * 100.0, 2),
                'within_10_pct': round((sum(1 for e in errs if e <= 10.0) / n_c) * 100.0, 2),
            }

        n_ir = len(inter_rater_abs_diffs)
        if n_human_total == 0:
            disclaimer = (
                f"Zero HUMAN_REVIEWED benchmarks finalized (all {len(results_by_id)} fixtures remain "
                f"PROVISIONAL or awaiting review). Certification readiness cannot be claimed yet."
            )
        elif n_human_total < TARGET_GOLDEN_SET_COUNT:
            disclaimer = (
                f"Preliminary small-sample metrics over N={n_human_total} finalized HUMAN_REVIEWED cases "
                f"(minimum golden-set target is {TARGET_GOLDEN_SET_COUNT}). Treat percentages with caution."
            )
        else:
            disclaimer = f"Golden-set cohort N={n_human_total} meets minimum review count ({TARGET_GOLDEN_SET_COUNT})."

        return {
            'tolerance_definition': f"|evaluator_overall - human_reference_overall| <= {TOLERANCE_POINTS:.1f} points",
            'tolerance_points': TOLERANCE_POINTS,
            'target_mae': 7.0,
            'target_agreement_pct': TARGET_AGREEMENT_PCT,
            'target_golden_set_count': TARGET_GOLDEN_SET_COUNT,
            'status_counts': status_counts,
            'n_human_reviewed': n_human_total,
            'n_human_scored': n_human_scored,
            'overall_mae': overall_mae,
            'agreement_within_tolerance_pct': agreement_pct,
            'meets_mae_target': (overall_mae is not None and overall_mae <= 7.0),
            'meets_tolerance_target': (agreement_pct is not None and agreement_pct >= TARGET_AGREEMENT_PCT),
            'meets_cohort_target': n_human_total >= TARGET_GOLDEN_SET_COUNT,
            'per_competency_agreement': per_competency,
            'critical_gate_confusion': confusion,
            'critical_gate_agreement_pct': gate_agreement_pct,
            'outliers': outliers,
            'alternative_design_reviews': alt_reviews,
            'reviewer_to_reviewer': {
                'n_dual_reviewed_scored': n_ir,
                'inter_rater_mae': round(sum(inter_rater_abs_diffs) / n_ir, 2) if n_ir else None,
                'inter_rater_within_7_pct': round((inter_rater_within_tol / n_ir) * 100.0, 2) if n_ir else None,
                'inter_rater_gate_agreement_pct': (
                    round((inter_rater_gate_matches / inter_rater_gate_total) * 100.0, 2)
                    if inter_rater_gate_total else None
                ),
                'disagreements_flagged': disagreements_flagged,
            },
            'small_sample_disclaimer': disclaimer,
        }
