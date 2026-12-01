"""Instruction packages, serialized under the parent program's row lock."""
from django.db import transaction
from django.utils.html import strip_tags
from shared.audit import log_event
from .models import Program, ProgramInstructionRevision


def instruction_content(program):
    def prompting(template):
        return {key: getattr(template, key) for key in ('id', 'name', 'levels', 'outcome_measurement', 'fading_hint_mode', 'fading_hint_settings')} if template else None
    return {
        'instructions': program.instructions,
        'instructions_html': program.instructions_html,
        'professional_instructions_html': program.professional_instructions_html,
        'prompting_template': prompting(program.prompting_template),
        'hidden_prompt_level_labels': program.hidden_prompt_level_labels,
        'targets': [dict(id=t.pk, name=t.name, sd_text=t.sd_text,
                         teaching_instructions=t.teaching_instructions, instructions_html=t.instructions_html,
                         sub_items=[{k: v for k, v in item.items() if k not in ('status', 'current_prompt_level_index')} for item in (t.sub_items or [])], sub_item_progression=t.sub_item_progression,
                         prompting_template=prompting(t.prompting_template))
                    for t in program.targets.select_related('prompting_template').order_by('id')],
        'materials': [dict(id=m.pk, title=m.title, material_type=m.material_type, file_name=m.file.name)
                      for m in program.materials.order_by('id')],
    }


def ensure_instruction_revision(program_id, actor=None):
    """First observation establishes a baseline; subsequent content changes append."""
    with transaction.atomic():
        program = Program.objects.select_for_update().get(pk=program_id)
        if program.is_template:
            return None
        content = instruction_content(program)
        latest = ProgramInstructionRevision.objects.filter(program=program).first()
        if latest is not None and latest.content == content:
            return latest
        revision = ProgramInstructionRevision.objects.create(
            program=program, number=latest.number + 1 if latest else 1, content=content,
            created_by=actor, author_name=(actor.full_name or actor.email) if actor else '')
        log_event('program_instruction_version_created', actor.pk if actor else None,
                  'program_instruction_revision', revision.pk,
                  {'program_id': program.pk, 'version': revision.number})
        return revision


def readable_sections(content):
    """Plain text for comparisons: never render historical HTML directly."""
    import re
    from html import unescape
    def text(value):
        return unescape(strip_tags(re.sub(r'<(?:br\s*/?|/p|/div|/li)>', '\n', value or '', flags=re.I))).strip()
    sections = [dict(key=key, title=title, text=text(content.get(key, ''))) for key, title in (
        ('instructions', 'Teaching instructions'), ('instructions_html', 'Instructions'),
        ('professional_instructions_html', 'Professional instructions'))]
    def prompt_text(template):
        if not template:
            return 'No prompt template'
        lines = [template['name']]
        for index, level in enumerate(template.get('levels', []), 1):
            parts = [f"{index}. {level.get('label', '')}"]
            if 'score' in level:
                parts.append(f"Score: {level['score']}")
            if 'weight' in level:
                parts.append(f"Weight: {level['weight']}")
            if level.get('is_success'):
                parts.append('Successful response')
            if level.get('exclude_from_fading'):
                parts.append('Excluded from fading')
            lines.append(' · '.join(parts))
        return '\n'.join(lines)
    sections.append(dict(key='prompting', title='Program prompting steps', text=prompt_text(content.get('prompting_template')) + '\nHidden levels: ' + ', '.join(content.get('hidden_prompt_level_labels', []))))
    for target in content.get('targets', []):
        lines = [target.get('sd_text', ''), target.get('teaching_instructions', ''), text(target.get('instructions_html', '')),
                 prompt_text(target.get('prompting_template'))]
        if target.get('sub_items'):
            lines += [target.get('sub_item_progression', ''), *[str(item.get('label', '')) for item in target['sub_items']]]
        sections.append(dict(key=f"target-{target['id']}", title=target['name'], text='\n'.join(x for x in lines if x)))
    sections.append(dict(key='materials', title='Learning materials', text='\n'.join(
        f"{m['title']} ({m['material_type']}) · {m['file_name'].rsplit('/', 1)[-1]}" for m in content.get('materials', []))))
    return sections
