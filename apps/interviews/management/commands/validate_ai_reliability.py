"""
Management command for controlled Stage 3 AI provider reliability validation.

Executes all deterministic mocked failover/guardrail checks inside an atomic
rolled-back block (zero persistent DB/quota mutations), and optionally executes
a single bounded live provider probe via `--live` without exposing secrets.
"""

import json

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.interviews.services.ai_reliability import AIReliabilityValidator
from apps.roadmaps.models import CareerPath


class Command(BaseCommand):
    help = "Validates Stage 3 AI gateway reliability, failover, schema safety, and outage recovery."

    def add_arguments(self, parser):
        parser.add_argument(
            '--live',
            action='store_true',
            help='Execute at most 1 bounded live Stage 3 JSON probe if provider API keys are present.',
        )
        parser.add_argument(
            '--json',
            action='store_true',
            help='Output machine-readable JSON validation report.',
        )

    def handle(self, *args, **options):
        User = get_user_model()
        live_mode = bool(options.get('live'))

        with transaction.atomic():
            se_cp = CareerPath.objects.filter(slug='software-engineer').first()
            temp_user = User.objects.create_user(
                username='__ai_reliability_probe__',
                email='__ai_reliability_probe__@example.invalid',
                password='TempProbePassword123!',
            )
            report = AIReliabilityValidator.run_validation(
                user=temp_user,
                career_path=se_cp,
                live=live_mode,
            )
            # Roll back probe user, ephemeral sessions, and usage rows cleanly
            transaction.set_rollback(True)

        if options.get('json'):
            self.stdout.write(json.dumps(report, indent=2))
        else:
            self.stdout.write(
                f"AI Reliability Validation: mocked={report['mocked_checks_passed']}/{report['mocked_checks_total']} passed"
            )
            for chk in report['mocked_checks']:
                lbl = 'PASS' if chk['passed'] else 'FAIL'
                self.stdout.write(f"  [{lbl}] ({chk['mode']}) {chk['id']}: {chk['detail']}")

            lp = report['live_probe']
            self.stdout.write(
                f"Live Probe: requested={lp['requested']}, executed={lp['executed']}, status={lp['status']}"
            )
            if lp.get('note'):
                self.stdout.write(f"  Note: {lp['note']}")
            for call in lp.get('calls', []):
                self.stdout.write(
                    f"  Live Call [{call.get('status')}]: op={call.get('operation')} "
                    f"provider={call.get('provider')} model={call.get('model')} "
                    f"latency={call.get('latency_ms')}ms tokens={call.get('tokens')}"
                )

        if report['mocked_checks_failed'] > 0:
            raise SystemExit(1)
