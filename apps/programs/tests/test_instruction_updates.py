"""Synthetic instruction-review workflows; no external services or environment files."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
from django.db import IntegrityError, transaction
from django.test import TestCase
from ninja.errors import HttpError
from pydantic import ValidationError
from apps.accounts.models import User, RolePermission
from apps.audit.models import AuditLog
from apps.clients.models import Client, ClientStaffAssignment
from apps.tenants.models import Organization
from apps.programs import api as programs
from apps.programs import instruction_api as api
from apps.programs.instruction_versions import ensure_instruction_revision, readable_sections
from apps.programs.models import (Program, Target, TargetStatus, PromptingTemplate, ProgramMaterial,
    ProgramInstructionRevision, ProgramInstructionAcknowledgment, ProgramInstructionQuestion)
from apps.programs.schemas import ProgramUpdateRequest, TargetUpdateRequest, BulkUpdateTargetsRequest, PromptingTemplateUpdateRequest
from apps.sessions.models import SessionRun
from apps.sessions.services import build_program_snapshot
from shared.tenancy import tenant_context, CrossOrganizationReferenceError


class InstructionUpdateTests(TestCase):
    def setUp(self):
        self.org = Organization(name='Synthetic clinic', slug='updates', schema_name='updates')
        self.other_org = Organization(name='Other synthetic clinic', slug='other-updates', schema_name='other_updates')
        Organization.objects.bulk_create([self.org, self.other_org])
        context = tenant_context(self.org.pk)
        context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.admin = self.user('supervisor', 'supervisor')
        self.staff = self.user('staff', 'staff')
        self.peer = self.user('peer', 'staff')
        self.unassigned = self.user('unassigned', 'staff')
        self.other_facility = self.user('other-facility', 'supervisor', external_admin_id=202)
        self.client = Client.objects.create(first_name='Synthetic', last_name='Client', external_id='501', external_admin_id=101)
        ClientStaffAssignment.objects.create(client=self.client, user=self.staff)
        ClientStaffAssignment.objects.create(client=self.client, user=self.peer)
        self.template = PromptingTemplate.objects.create(name='Synthetic prompts', created_by=self.admin, levels=[{'label': 'Independent', 'score': 1}])
        self.program = Program.objects.create(name='Synthetic program', external_client_id=self.client.pk,
            instructions='Original instructions', instructions_html='<p>Original <b>rich text</b></p>',
            professional_instructions_html='<p>Staff information</p>', prompting_template=self.template, created_by=self.admin)
        TargetStatus.objects.create(key='probe', label='Probe', is_staff_visible=True)
        self.target = Target.objects.create(program=self.program, name='Synthetic target', status='probe',
            teaching_instructions='Original target steps', prompting_template=self.template)
        self.baseline = ensure_instruction_revision(self.program.pk)

    def user(self, name, role, **kwargs):
        return User.objects.create_user(f'{name}@example.test', role=role, **dict(dict(organization=self.org, external_admin_id=101), **kwargs))

    def request(self, user=None):
        return SimpleNamespace(user=user or self.admin, tenant=self.org, _jwt_payload={'org_id': self.org.pk})

    def denied(self, status, endpoint, *args):
        with self.assertRaises(HttpError) as error:
            endpoint(*args)
        self.assertEqual(error.exception.status_code, status)

    def change(self, **kwargs):
        with patch('apps.notifications.service.notify_program_modified'):
            programs.update_program(self.request(), self.program.pk, ProgramUpdateRequest(**dict(dict(instructions='Updated instructions'), **kwargs)))
        return ProgramInstructionRevision.objects.filter(program=self.program).first()

    def test_baseline_is_stable_and_repeated_reads_do_not_create_versions(self):
        self.assertEqual(self.baseline.number, 1)
        self.assertEqual(ensure_instruction_revision(self.program.pk).pk, self.baseline.pk)
        self.assertEqual(api.pending(self.request(self.staff), self.client.pk), [])
        self.assertEqual(api.versions(self.request(self.staff), self.program.pk)['latest_id'], self.baseline.pk)
        self.assertEqual(ProgramInstructionRevision.objects.count(), 1)

    def test_program_edit_versions_only_instruction_changes(self):
        with patch('apps.notifications.service.notify_program_modified'):
            programs.update_program(self.request(), self.program.pk, ProgramUpdateRequest(name='Renamed'))
        self.assertEqual(ProgramInstructionRevision.objects.count(), 1)
        current = self.change()
        self.assertEqual(current.number, 2)
        self.assertEqual(current.created_by_id, self.admin.pk)
        self.baseline.refresh_from_db()
        self.assertEqual(self.baseline.content['instructions'], 'Original instructions')
        self.change()
        self.assertEqual(ProgramInstructionRevision.objects.count(), 2)

    def test_target_instruction_changes_and_bulk_prompt_updates_are_versioned(self):
        with patch('apps.notifications.service.notify_program_modified'):
            programs.update_target(self.request(), self.target.pk, TargetUpdateRequest(teaching_instructions='New steps'))
        self.assertEqual(ProgramInstructionRevision.objects.first().content['targets'][0]['teaching_instructions'], 'New steps')
        alternate = PromptingTemplate.objects.create(name='Alternate', levels=[{'label': 'Verbal', 'score': 0}])
        programs.bulk_update_targets(self.request(), self.program.pk, BulkUpdateTargetsRequest(target_ids=[self.target.pk], prompting_template_id=alternate.pk))
        self.assertEqual(ProgramInstructionRevision.objects.first().number, 3)

    def test_shared_prompt_edit_is_detected_on_next_review(self):
        self.template.levels = [{'label': 'Verbal', 'score': 0}]
        self.template.save()
        api.versions(self.request(), self.program.pk)
        self.assertEqual(ProgramInstructionRevision.objects.first().number, 2)
        self.assertEqual(self.baseline.content['prompting_template']['levels'][0]['label'], 'Independent')

    def test_shared_prompt_api_edits_record_each_version(self):
        RolePermission.objects.create(organization=self.org, role='supervisor', permissions={'settings_prompting_templates_edit': True})
        for index in range(2):
            programs.update_prompting_template(self.request(), self.template.pk,
                PromptingTemplateUpdateRequest(name=f'Synthetic prompts {index}'))
        self.assertEqual(ProgramInstructionRevision.objects.first().number, 3)
        self.assertEqual(ProgramInstructionRevision.objects.count(), 3)

    def test_automatic_target_and_step_status_changes_do_not_request_review(self):
        self.target.sub_items = [{'key': 'step1', 'label': 'Synthetic step', 'status': 'probe'}]
        self.target.save()
        revision = ensure_instruction_revision(self.program.pk)
        self.target.sub_items[0]['status'] = 'mastered'
        self.target.current_prompt_level_index = 1
        self.target.status = 'mastered'
        self.target.save()
        self.assertEqual(ensure_instruction_revision(self.program.pk).pk, revision.pk)

    def test_material_references_are_frozen_and_changes_detected(self):
        material = ProgramMaterial.objects.create(program=self.program, title='Synthetic visual', material_type='document',
            file='synthetic/visual.pdf', content_type='application/pdf', file_size=12)
        current = ensure_instruction_revision(self.program.pk)
        self.assertEqual(current.content['materials'][0]['file_name'], 'synthetic/visual.pdf')
        programs.delete_program_material(self.request(), material.pk)
        self.assertEqual(ProgramInstructionRevision.objects.first().number, current.number + 1)
        current.refresh_from_db()
        self.assertEqual(len(current.content['materials']), 1)

    def test_failed_edit_rolls_back_revision_and_instructions(self):
        with patch('apps.programs.instruction_versions.ProgramInstructionRevision.objects.create', side_effect=RuntimeError('Synthetic failure')):
            with self.assertRaises(RuntimeError):
                self.change()
        self.program.refresh_from_db()
        self.assertEqual(self.program.instructions, 'Original instructions')
        self.assertEqual(ProgramInstructionRevision.objects.count(), 1)

    def test_acknowledgment_exact_version_and_idempotent_retry(self):
        current = self.change()
        first = api.acknowledge(self.request(self.staff), current.pk)
        again = api.acknowledge(self.request(self.staff), current.pk)
        self.assertEqual(first, again)
        self.assertEqual(ProgramInstructionAcknowledgment.objects.count(), 1)
        self.assertEqual(api.pending(self.request(self.staff), self.client.pk), [])
        newer = self.change(instructions='Another update')
        self.assertEqual(api.pending(self.request(self.staff), self.client.pk)[0]['revision_id'], newer.pk)
        api.acknowledge(self.request(self.staff), current.pk)
        self.assertEqual(len(api.pending(self.request(self.staff), self.client.pk)), 1)
        self.assertEqual(ProgramInstructionAcknowledgment.objects.count(), 1)
        self.assertEqual(AuditLog.objects.filter(model='ProgramInstructionAcknowledgment').count(), 1)

    def test_receipt_unique_constraint(self):
        api.acknowledge(self.request(self.staff), self.baseline.pk)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ProgramInstructionAcknowledgment.objects.create(revision=self.baseline, reviewer=self.staff)

    def test_roster_and_question_privacy(self):
        current = self.change()
        api.acknowledge(self.request(self.staff), current.pk)
        _, question = api.ask(self.request(self.staff), current.pk, api.MessageInput(message='Which materials should I use?'))
        own = api.revision_detail(self.request(self.staff), current.pk)
        peer = api.revision_detail(self.request(self.peer), current.pk)
        manager = api.revision_detail(self.request(), current.pk)
        self.assertEqual(len(own['questions']), 1)
        self.assertEqual(peer['questions'], [])
        self.assertEqual(own['staff'], [])
        self.assertEqual({r['user_id'] for r in manager['staff']}, {self.staff.pk, self.peer.pk})
        self.assertIsNotNone(next(r for r in manager['staff'] if r['user_id'] == self.staff.pk)['reviewed_at'])
        self.assertIsNone(next(r for r in manager['staff'] if r['user_id'] == self.peer.pk)['reviewed_at'])
        self.denied(403, api.answer, self.request(self.peer), question['id'], api.MessageInput(message='Wrong actor'))
        api.answer(self.request(), question['id'], api.MessageInput(message='Use the blue visual.'))
        self.denied(409, api.answer, self.request(), question['id'], api.MessageInput(message='Overwrite'))
        self.assertEqual(api.revision_detail(self.request(self.staff), current.pk)['questions'][0]['answer'], 'Use the blue visual.')
        self.assertEqual(ProgramInstructionAcknowledgment.objects.count(), 1)  # Questions never imply review.

    def test_inactive_assignments_not_in_tracking_and_revoked_access_denied(self):
        ClientStaffAssignment.objects.filter(client=self.client, user=self.peer).update(is_active=False)
        self.assertEqual([r['user_id'] for r in api.revision_detail(self.request(), self.baseline.pk)['staff']], [self.staff.pk])
        self.denied(404, api.versions, self.request(self.peer), self.program.pk)
        self.denied(404, api.acknowledge, self.request(self.peer), self.baseline.pk)
        self.denied(404, api.ask, self.request(self.peer), self.baseline.pk, api.MessageInput(message='Question'))

    def test_cross_facility_and_unassigned_staff_cannot_guess_ids(self):
        for actor in [self.other_facility, self.unassigned]:
            self.denied(404, api.versions, self.request(actor), self.program.pk)
            self.denied(404, api.revision_detail, self.request(actor), self.baseline.pk)
            self.denied(404, api.acknowledge, self.request(actor), self.baseline.pk)
            self.denied(404, api.pending, self.request(actor), self.client.pk)

    def test_cross_organization_and_question_id_denied(self):
        with tenant_context(self.other_org.pk):
            self.denied(404, api.revision_detail, self.request(), self.baseline.pk)
            self.denied(404, api.acknowledge, self.request(), self.baseline.pk)
        _, question = api.ask(self.request(self.staff), self.baseline.pk, api.MessageInput(message='Question'))
        self.denied(404, api.answer, self.request(self.other_facility), question['id'], api.MessageInput(message='Wrong facility'))
        self.assertFalse(ProgramInstructionQuestion.objects.get(pk=question['id']).answered_at)

    def test_roles_and_permission_rejections(self):
        for role in ['caregiver', 'reporting', 'sales']:
            actor = SimpleNamespace(role=role)
            self.denied(403, api.versions, self.request(actor), self.program.pk)
            self.denied(403, api.acknowledge, self.request(actor), self.baseline.pk)
        RolePermission.objects.create(organization=self.org, role='supervisor', permissions={'client_programs_edit': False})
        _, question = api.ask(self.request(self.staff), self.baseline.pk, api.MessageInput(message='Question'))
        self.denied(403, api.answer, self.request(), question['id'], api.MessageInput(message='Answer'))
        RolePermission.objects.create(organization=self.org, role='staff', permissions={p: False for p in programs._PROGRAM_READ_PERMISSIONS})
        self.denied(403, api.revision_detail, self.request(self.staff), self.baseline.pk)

    def test_template_library_has_no_client_acknowledgments(self):
        template = Program.objects.create(name='Library', is_template=True, created_by=self.admin)
        self.assertIsNone(ensure_instruction_revision(template.pk))
        self.denied(404, api.versions, self.request(), template.pk)

    def test_snapshot_fixes_version_program_and_target_instructions(self):
        snapshot = build_program_snapshot(self.client.pk)
        frozen = deepcopy(snapshot)
        session = SessionRun.objects.create(external_client_id=self.client.pk, staff=self.staff, program_snapshot=snapshot)
        row = snapshot['programs'][0]
        self.assertEqual(row['instruction_revision_id'], self.baseline.pk)
        self.assertEqual(row['instructions'], 'Original instructions')
        self.assertEqual(row['professional_instructions_html'], '<p>Staff information</p>')
        self.assertEqual(row['targets'][0]['teaching_instructions'], 'Original target steps')
        self.change()
        self.assertEqual(snapshot, frozen)
        session.refresh_from_db()
        self.assertEqual(session.program_snapshot, frozen)
        self.assertEqual(build_program_snapshot(self.client.pk)['programs'][0]['instruction_version'], 2)
        self.assertEqual(ProgramInstructionAcknowledgment.objects.count(), 0)  # Snapshot does not require review.

    def test_comparison_escapes_html_and_message_validation(self):
        sections = readable_sections({'instructions_html': '<p>Hello &amp; goodbye</p><script>unsafe()</script>'})
        text = next(x['text'] for x in sections if x['key'] == 'instructions_html')
        self.assertNotIn('<script>', text)
        self.assertIn('Hello & goodbye', text)
        for value in [' ', '', 'x' * 5001]:
            with self.assertRaises(ValidationError):
                api.MessageInput(message=value)

    def test_http_is_jwt_only_and_serializes_dates(self):
        from ninja.testing import TestClient
        client = TestClient(api.router)
        self.assertEqual(client.get(f'/programs/{self.program.pk}').status_code, 401)
        self.assertEqual(client.get(f'/programs/{self.program.pk}', headers={'X-API-Key': 'synthetic'}).status_code, 401)
        kwargs = dict(user=self.staff, tenant=self.org, _jwt_payload={'org_id': self.org.pk}, headers={'Authorization': 'Bearer synthetic'})
        with patch.object(api.jwt_auth, 'authenticate', return_value=self.staff):
            response = client.get(f'/programs/{self.program.pk}', **kwargs)
            self.assertEqual(response.status_code, 200)
            self.assertIsInstance(response.json()['versions'][0]['created_at'], str)
            response = client.post(f'/revisions/{self.baseline.pk}/acknowledge', json={}, **kwargs)
            self.assertEqual(response.status_code, 200)
