"""
Server-Side Human Validation Gate for Career Readiness Certification.

Verifies real finalized human-review calibration evidence (not synthetic PROVISIONAL
fixtures) AND explicit project-owner approval before Certification Mode decisions or
certificate issuance are permitted. Cannot be bypassed via URL params, POST fields,
frontend flags, or manually edited sessions.
"""

from pathlib import Path
from typing import Any, Dict, List, Optional

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, transaction
from django.utils import timezone

from apps.interviews.models import CertificationValidationApproval
from apps.interviews.services.calibration import CalibrationRunner
from apps.interviews.services.calibration_review import (
    MATERIAL_OVERALL_DIFF_THRESHOLD,
    TARGET_AGREEMENT_PCT,
    TARGET_GOLDEN_SET_COUNT,
)


CERT_VALIDATION_MIN_CASES = TARGET_GOLDEN_SET_COUNT  # 25 finalized HUMAN_REVIEWED benchmarks
CERT_VALIDATION_MAX_MAE = MATERIAL_OVERALL_DIFF_THRESHOLD  # <= 7.0 points
CERT_VALIDATION_MIN_AGREEMENT_PCT = TARGET_AGREEMENT_PCT  # >= 90.0% within +/-7.0pt tolerance


class ValidationNotApprovedError(PermissionDenied):
    """Raised when certification execution or issuance is attempted while validation is blocked."""


class CertificationValidationGate:
    """
    Authoritative gate checking empirical human-golden-set agreement AND
    explicit DB-persisted project-owner validation approval.
    """

    @classmethod
    def check_empirical_criteria(
        cls,
        *,
        dataset_path: Optional[Path] = None,
        review_store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        suite = CalibrationRunner.run_suite(
            dataset_path=dataset_path,
            review_store_path=review_store_path,
        )
        hm = suite['human_agreement_metrics']
        status_counts = hm.get('status_counts') or {}
        confusion = hm.get('critical_gate_confusion') or {}

        n_reviewed = int(hm.get('n_human_reviewed', 0))
        overall_mae = hm.get('overall_mae')
        agreement_pct = hm.get('agreement_within_tolerance_pct')
        needs_adjudication = int(status_counts.get('NEEDS_ADJUDICATION', 0))
        false_passes = int(confusion.get('fp', 0))
        false_fails = int(confusion.get('fn', 0))

        failures: List[str] = []
        reason_codes: List[str] = []

        if n_reviewed < CERT_VALIDATION_MIN_CASES:
            reason_codes.append('INSUFFICIENT_HUMAN_REVIEWS')
            failures.append(
                f"Only {n_reviewed}/{CERT_VALIDATION_MIN_CASES} finalized HUMAN_REVIEWED golden-set cases completed."
            )

        if overall_mae is None or float(overall_mae) > CERT_VALIDATION_MAX_MAE:
            reason_codes.append('MAE_EXCEEDS_THRESHOLD')
            failures.append(
                f"Overall MAE ({overall_mae}) must be <= {CERT_VALIDATION_MAX_MAE:.1f} points."
            )

        if agreement_pct is None or float(agreement_pct) < CERT_VALIDATION_MIN_AGREEMENT_PCT:
            reason_codes.append('AGREEMENT_BELOW_THRESHOLD')
            failures.append(
                f"Tolerance agreement ({agreement_pct}%) must be >= {CERT_VALIDATION_MIN_AGREEMENT_PCT:.1f}%."
            )

        if needs_adjudication > 0:
            reason_codes.append('UNRESOLVED_DISAGREEMENTS')
            failures.append(
                f"{needs_adjudication} calibration case(s) remain flagged in NEEDS_ADJUDICATION."
            )

        if false_passes > 0:
            reason_codes.append('CRITICAL_FALSE_PASSES_PRESENT')
            failures.append(
                f"{false_passes} critical-gate false pass(es) remain vs human golden references."
            )

        if false_fails > 0:
            reason_codes.append('CRITICAL_GATE_MISMATCHES_PRESENT')
            failures.append(
                f"{false_fails} critical-gate false fail mismatch(es) remain vs human golden references."
            )

        return {
            'empirical_passed': len(failures) == 0,
            'blueprint_version': suite['blueprint_version'],
            'calibration_version': suite['calibration_version'],
            'n_human_reviewed': n_reviewed,
            'min_required_cases': CERT_VALIDATION_MIN_CASES,
            'provisional_count': int(status_counts.get('PROVISIONAL', 0)),
            'awaiting_second_review': int(status_counts.get('AWAITING_SECOND_REVIEW', 0)),
            'needs_adjudication': needs_adjudication,
            'overall_mae': overall_mae,
            'max_mae_threshold': CERT_VALIDATION_MAX_MAE,
            'agreement_within_tolerance_pct': agreement_pct,
            'min_agreement_threshold_pct': CERT_VALIDATION_MIN_AGREEMENT_PCT,
            'critical_false_passes': false_passes,
            'critical_false_fails': false_fails,
            'reason_codes': reason_codes,
            'failures': failures,
            'metrics': hm,
        }

    @classmethod
    def evaluate(
        cls,
        *,
        blueprint_version: str = 'se-bp-2026.1',
        calibration_version: str = 'se-cal-2026.1',
        policy_version: str = 'cert-pol-2026.1',
        dataset_path: Optional[Path] = None,
        review_store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """
        Evaluates live human-review metrics AND DB sign-off state cleanly.
        Always evaluates BLOCKED while empirical criteria or sign-off fail.
        """
        emp = cls.check_empirical_criteria(
            dataset_path=dataset_path,
            review_store_path=review_store_path,
        )
        try:
            approval = (
                CertificationValidationApproval.objects.filter(
                    blueprint_version=blueprint_version,
                    calibration_version=calibration_version,
                    certification_policy_version=policy_version,
                    is_approved=True,
                    revoked_at__isnull=True,
                )
                .select_related('approved_by')
                .order_by('-approved_at')
                .first()
            )
        except DatabaseError:
            approval = None

        failures = list(emp['failures'])
        reason_codes = list(emp['reason_codes'])
        if emp.get('blueprint_version') != blueprint_version:
            reason_codes.append('BLUEPRINT_VERSION_MISMATCH')
            failures.append(
                f"Active calibration blueprint '{emp.get('blueprint_version')}' does not match '{blueprint_version}'."
            )
        if emp.get('calibration_version') != calibration_version:
            reason_codes.append('CALIBRATION_VERSION_MISMATCH')
            failures.append(
                f"Active calibration dataset '{emp.get('calibration_version')}' does not match '{calibration_version}'."
            )
        if not approval:
            reason_codes.append('MISSING_OWNER_APPROVAL')
            failures.append("Explicit project-owner approval of the human validation report is not recorded.")

        approved = (
            emp['empirical_passed']
            and emp.get('blueprint_version') == blueprint_version
            and emp.get('calibration_version') == calibration_version
            and (approval is not None)
        )
        if not approved and 'VALIDATION_NOT_APPROVED' not in reason_codes:
            reason_codes.insert(0, 'VALIDATION_NOT_APPROVED')

        return {
            'approved': approved,
            'status': 'APPROVED' if approved else 'BLOCKED',
            'reason_codes': reason_codes,
            'failures': failures,
            'approval_record': approval,
            'blueprint_version': blueprint_version,
            'calibration_version': calibration_version,
            'certification_policy_version': policy_version,
            'empirical': emp,
        }

    @classmethod
    def approve_validation(
        cls,
        approver_user,
        *,
        blueprint_version: str = 'se-bp-2026.1',
        calibration_version: str = 'se-cal-2026.1',
        policy_version: str = 'cert-pol-2026.1',
        notes: str = '',
        dataset_path: Optional[Path] = None,
        review_store_path: Optional[Path] = None,
    ) -> CertificationValidationApproval:
        """
        Records formal project-owner sign-off ONLY if real human-reviewed golden-set
        metrics satisfy every empirical threshold right now.
        """
        if not approver_user or not getattr(approver_user, 'is_authenticated', False):
            raise PermissionDenied("Authentication required to approve validation.")
        if not (getattr(approver_user, 'is_active', False) and getattr(approver_user, 'is_staff', False)):
            raise PermissionDenied("Staff permissions required to approve validation.")

        emp = cls.check_empirical_criteria(
            dataset_path=dataset_path,
            review_store_path=review_store_path,
        )
        if not emp['empirical_passed']:
            raise ValidationError(
                "Cannot approve Certification Validation Gate while empirical criteria fail: "
                + "; ".join(emp['failures'])
            )

        clean_notes = str(notes or '').strip()
        if len(clean_notes) < 10:
            raise ValidationError("Approval requires written sign-off notes (>= 10 characters).")

        now = timezone.now()
        with transaction.atomic():
            # Revoke any older unrevoked records for this tuple before inserting new sign-off
            CertificationValidationApproval.objects.filter(
                blueprint_version=blueprint_version,
                calibration_version=calibration_version,
                certification_policy_version=policy_version,
                is_approved=True,
                revoked_at__isnull=True,
            ).update(
                is_approved=False,
                revoked_at=now,
                revocation_reason='Superseded by newer validation approval.',
            )

            rec = CertificationValidationApproval.objects.create(
                blueprint_version=blueprint_version,
                calibration_version=calibration_version,
                certification_policy_version=policy_version,
                is_approved=True,
                approved_by=approver_user,
                approved_at=now,
                metrics_snapshot={
                    'n_human_reviewed': emp['n_human_reviewed'],
                    'overall_mae': emp['overall_mae'],
                    'agreement_within_tolerance_pct': emp['agreement_within_tolerance_pct'],
                    'critical_false_passes': emp['critical_false_passes'],
                    'critical_false_fails': emp['critical_false_fails'],
                },
                approval_notes=clean_notes,
                audit_log=[
                    {
                        'timestamp': now.isoformat(),
                        'event': 'VALIDATION_APPROVED',
                        'actor': approver_user.username,
                        'actor_id': int(approver_user.id),
                        'notes': clean_notes,
                    }
                ],
            )
            return rec

    @classmethod
    def revoke_validation(
        cls,
        actor_user,
        *,
        blueprint_version: str = 'se-bp-2026.1',
        calibration_version: str = 'se-cal-2026.1',
        policy_version: str = 'cert-pol-2026.1',
        reason: str = 'Revoked by administrator',
    ) -> int:
        if not (actor_user and actor_user.is_active and actor_user.is_staff):
            raise PermissionDenied("Staff permissions required.")
        now = timezone.now()
        with transaction.atomic():
            active = list(
                CertificationValidationApproval.objects.select_for_update().filter(
                    blueprint_version=blueprint_version,
                    calibration_version=calibration_version,
                    certification_policy_version=policy_version,
                    is_approved=True,
                    revoked_at__isnull=True,
                )
            )
            for row in active:
                log = list(row.audit_log or [])
                log.append({
                    'timestamp': now.isoformat(),
                    'event': 'VALIDATION_REVOKED',
                    'actor': actor_user.username,
                    'actor_id': int(actor_user.id),
                    'reason': str(reason or '')[:255],
                })
                row.is_approved = False
                row.revoked_at = now
                row.revocation_reason = str(reason or '')[:255]
                row.audit_log = log
                row.save(update_fields=['is_approved', 'revoked_at', 'revocation_reason', 'audit_log', 'updated_at'])
            return len(active)
