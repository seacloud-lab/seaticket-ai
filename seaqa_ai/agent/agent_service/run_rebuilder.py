"""Rebuild an AgentTask and phase context from a persisted agent run."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from uuid import uuid4

from seaqa_ai.agent.agent_service.phase_promoters import AgentPhasePromoter, _RecordInputFormatter
from seaqa_ai.agent.models import AgentEvent, AgentTask
from seaqa_ai.agent.models.phase import AgentPhaseSpec
from seaqa_ai.agent.tasks_manager.constants import AGENT_TASK_SCHEMA_VERSION
from seaqa_ai.utils.record import read_record
from seaqa_ai.utils.record.identity import identity_key
from seaqa_ai.agent.utils.suggestion_drafts import SuggestionDraftStore
from seaqa_ai.db.models import ProjectConnection
from seaqa_ai.utils import parse_datetime, parse_json, uuid_str_to_32_chars
from seaqa_ai.utils.constants import (
    AIScenario,
    ConnectionType,
    LLMCallPurpose,
    MODEL_REASONING_TIER,
)
from seaqa_ai.utils.llm_api import (
    get_completion_client_by_model_tier,
    get_responses_client_by_model_id,
)
from seaqa_ai.agent.agent_service.constants import LINKED_TICKET_TRACE_EVENT_TYPES


logger = logging.getLogger(__name__)

_REANALYSIS_ROUTER_SYSTEM_PROMPT = (
    'You decide whether a user regeneration instruction requires re-running the '
    'Analysis phase (which can search issues, tickets, and documents and read '
    'records) before regenerating suggestions.\n'
    'Return ONLY a JSON object: {"needs_reanalysis": true} or {"needs_reanalysis": false}.\n'
    'Set needs_reanalysis to true when the instruction asks to search, find, look up, '
    'verify, or check external records/documentation/similar tickets/known issues, '
    'or requests an action that requires evidence not present in the existing analysis '
    '(for example, linking to an existing ticket when no verified related_ticket is '
    'available).\n'
    'Set needs_reanalysis to false when the instruction only edits, rewrites, '
    'translates, shortens, changes tone/format, modifies fields (such as title, '
    'priority, labels, type), removes suggestions, or can be satisfied directly from '
    'the existing analysis and current suggestions.\n'
    'When uncertain, prefer true.'
)


def regenerate_agent_suggestions(
    app,
    *,
    project_uuid,
    run,
    phase_actions,
    user_instruction,
    previous_drafts=None,
    original_suggestions=None,
    removed_suggestion_ids=None,
):
    """Rebuild context from a persisted run and generate suggestion drafts."""
    from seaqa_ai.agent.agent_service import AgentService

    project = app.seaqa_db.get_project_by_uuid(project_uuid)
    if not project:
        raise ValueError('Project not found.')
    project = _build_agent_project_context(app, project)

    task = rebuild_agent_task(project_uuid, run)
    agent_service = AgentService(app, project)
    context = agent_service._build_context(task)

    trigger_record = read_record(
        source_type=task.trigger_event.source_type,
        connection_id=task.trigger_event.connection_id,
        record_id=task.trigger_event.record_id,
        project_uuid=task.project_uuid,
        app=app,
        context=context,
    )
    tracer, trace_context = agent_service._build_trace_context(
        task, context, trigger_record,
    )
    context.update(trace_context)
    _ensure_linked_ticket_from_owner(app, task, run, context)
    context['run_id'] = run.get('_pk') or run.get('id')
    regeneration_tools = AgentPhaseSpec.get_skill_metadata(
        task.trigger_event.event_type, 'regeneration',
    ).get('tools', [])
    drafts = SuggestionDraftStore(
        original_suggestions,
        previous_drafts,
        removed_suggestion_ids,
        allowed_tools=regeneration_tools,
    )
    context['suggestion_drafts'] = drafts

    promoter = AgentPhasePromoter(
        app,
        task,
        get_responses_client_by_model_id(
            app.data_logger,
            ((project.get('settings') or {}).get('agent') or {}).get('model'),
        ),
        tracer,
        context,
        project_prompt=(project.get('settings') or {}).get('prompt', ''),
    )
    phase_outputs = restore_phase_outputs(promoter, phase_actions)
    promoter.result.update(phase_outputs)
    resume_from = _resume_from(phase_outputs)
    if resume_from == 'regeneration' and _needs_reanalysis(
        app,
        user_instruction=user_instruction,
        analysis_output=phase_outputs.get('analysis') or {},
        current_suggestions=drafts.snapshot(),
        context=context,
    ):
        resume_from = 'analysis'
    promoter.start_regeneration(
        user_instruction,
        error_message=run.get('error_message') or None,
        resume_from=resume_from,
    )
    executed_phases = (
        ('prelude', 'analysis') if resume_from == 'prelude'
        else ('analysis',) if resume_from == 'analysis'
        else ()
    )
    new_phase_outputs = {
        phase: promoter.result[phase]
        for phase in executed_phases
        if isinstance(promoter.result.get(phase), dict)
    }
    return {
        'suggestions': drafts.snapshot(),
        'removed_suggestion_ids': drafts.removed_ids(),
        'regeneration_report': promoter.result.get('regeneration') or '',
        'phase_outputs': new_phase_outputs,
    }


def rebuild_agent_task(project_uuid, run) -> AgentTask:
    event = _parse_run_event(run.get('event'))
    trigger_source = event.get('trigger_source')
    if not isinstance(trigger_source, dict):
        raise ValueError('Run event is missing trigger_source.')

    source_type = str(trigger_source.get('type') or '').strip()
    if not source_type:
        raise ValueError('trigger_source.type is required.')
    connection_id, record_id = _parse_source_id(trigger_source.get('id'))
    if not event.get('type'):
        raise ValueError('Run event is missing type.')

    received_at = parse_datetime(run.get('started_at')) or datetime.now(timezone.utc)
    agent_event = AgentEvent(
        project_uuid=project_uuid,
        source_type=source_type,
        record_id=record_id,
        event=event,
        connection_id=connection_id,
        modified_time=None,
        received_at=received_at,
    )
    return AgentTask(
        schema_version=AGENT_TASK_SCHEMA_VERSION,
        task_id=str(uuid4()),
        project_uuid=project_uuid,
        trigger_event=agent_event,
        created_at=datetime.now(timezone.utc),
    )


def restore_phase_outputs(promoter, phase_actions) -> dict:
    outputs = {}
    completed = _completed_phase_outputs(phase_actions)

    prelude_output = completed.get('prelude')
    if prelude_output is not None:
        trigger_identity = _RecordInputFormatter.trigger_record_identity(promoter.task)
        linked_ticket_identity = promoter.context.get('linked_ticket_identity')
        selected_records = prelude_output.get('event_related_records', [])
        _reload_selected_records(promoter, selected_records)
        prelude_output['event_related_records'] = (
            _RecordInputFormatter.build_event_related_records(
                trigger_identity,
                linked_ticket_identity,
                selected_records,
                promoter.context,
            )
        )
        outputs['prelude'] = prelude_output

    analysis_output = completed.get('analysis')
    if analysis_output is not None:
        analysis_output['reference_related_records'] = (
            _RecordInputFormatter.build_reference_related_records(
                analysis_output.get('sources', []),
            )
        )
        outputs['analysis'] = analysis_output

    return outputs


def _reload_selected_records(promoter, records):
    """Reload persisted Prelude selections; filtering accepts only loaded records."""
    if not isinstance(records, list):
        return
    loaded_records = promoter.context['loaded_records']
    for record in records:
        record_key = identity_key(record)
        if record_key is None or loaded_records.contains(record):
            continue
        source_type, connection_id, record_id = record_key
        try:
            read_record(
                source_type=source_type,
                connection_id=connection_id,
                record_id=record_id,
                project_uuid=promoter.task.project_uuid,
                app=promoter.app,
                context=promoter.context,
            )
        except Exception:
            logger.warning(
                'Failed to reload record %s:%s:%s while rebuilding run context.',
                source_type,
                connection_id,
                record_id,
                exc_info=True,
            )


def _resume_from(phase_outputs) -> str:
    if 'analysis' in phase_outputs:
        return 'regeneration'
    if 'prelude' in phase_outputs:
        return 'analysis'
    return 'prelude'


def _needs_reanalysis(
    app,
    *,
    user_instruction,
    analysis_output,
    current_suggestions,
    context,
) -> bool:
    instruction = str(user_instruction or '').strip()
    if not instruction:
        return False

    analysis_summary = {
        'analysis_report': str(analysis_output.get('analysis_report') or '')[:2000],
        'recommended_actions': analysis_output.get('recommended_actions'),
        'related_ticket': analysis_output.get('related_ticket'),
        'skip_handling': analysis_output.get('skip_handling'),
    }
    suggestions_summary = [
        {
            'tool_name': item.get('tool_name'),
            'status': item.get('status'),
        }
        for item in (current_suggestions or [])
        if isinstance(item, dict)
    ]
    user_payload = json.dumps(
        {
            'user_instruction': instruction,
            'existing_analysis': analysis_summary,
            'current_suggestions': suggestions_summary,
        },
        ensure_ascii=False,
    )
    try:
        client = get_completion_client_by_model_tier(
            app.data_logger,
            MODEL_REASONING_TIER.LOW.value,
        )
        client.timeout = 15
        response = client.completion(
            messages=[
                {'role': 'system', 'content': _REANALYSIS_ROUTER_SYSTEM_PROMPT},
                {'role': 'user', 'content': user_payload},
            ],
            response_format={'type': 'json_object'},
            purpose=LLMCallPurpose.ROUTE_REGENERATION,
            context={
                'scenario': AIScenario.AGENT.value,
                'project_uuid': context.get('project_uuid'),
                'run_id': context.get('run_id'),
            },
        )
        content = response.choices[0].message.content if response.choices else ''
        parsed = parse_json(content)
        if isinstance(parsed, dict) and isinstance(parsed.get('needs_reanalysis'), bool):
            return parsed['needs_reanalysis']
        logger.warning(
            'Unexpected reanalysis router output %r; defaulting to re-analysis.',
            content,
        )
        return True
    except Exception:
        logger.warning(
            'Failed to classify whether regeneration needs re-analysis; defaulting to re-analysis.',
            exc_info=True,
        )
        return True


def _completed_phase_outputs(phase_actions) -> dict:
    outputs = {}
    if not isinstance(phase_actions, list):
        return outputs
    for action in phase_actions:
        if not isinstance(action, dict):
            continue
        action_type = action.get('action_type') or action.get('type')
        if action_type not in ('prelude', 'analysis'):
            continue
        if str(action.get('status') or '').strip() and action.get('status') != 'completed':
            continue
        parsed = parse_json(action.get('result'))
        if isinstance(parsed, dict):
            outputs[action_type] = parsed
    return outputs


def _parse_run_event(raw_event) -> dict:
    parsed = parse_json(raw_event)
    if not isinstance(parsed, dict):
        raise ValueError('Run event is invalid.')
    return parsed


def _parse_source_id(source_id):
    source_id = str(source_id or '').strip()
    if not source_id:
        raise ValueError('trigger_source.id is required.')
    if '_' in source_id:
        connection_id, record_id = source_id.split('_', 1)
        return int(connection_id), int(record_id)
    return None, int(source_id)


def _ensure_linked_ticket_from_owner(app, task, run, context):
    if task.trigger_event.event_type not in LINKED_TICKET_TRACE_EVENT_TYPES:
        return
    if context.get('linked_ticket_identity'):
        return
    if run.get('owner_source_type') != 'ticket':
        return
    try:
        ticket_id = int(run.get('owner_source_id'))
    except (TypeError, ValueError):
        return
    try:
        linked_ticket_record = read_record(
            source_type='ticket',
            connection_id=None,
            record_id=ticket_id,
            project_uuid=task.project_uuid,
            app=app,
            context=context,
        )
    except Exception:
        logger.warning(
            'Failed to load owner ticket %s while rebuilding run context.',
            ticket_id,
            exc_info=True,
        )
        return
    context['linked_ticket_record'] = linked_ticket_record
    context['linked_ticket_identity'] = {
        'source_type': 'ticket',
        'connection_id': None,
        'record_id': int(linked_ticket_record.get('_pk') or ticket_id),
    }
    context['source_type'] = 'ticket'
    context['source_id'] = ticket_id
    context['source_title'] = linked_ticket_record.get('title', '') or run.get('owner_source_title', '')


def _build_agent_project_context(app, project):
    project = dict(project)
    project_uuid = uuid_str_to_32_chars(project['uuid'])
    connection_types = {
        'document_connections': ConnectionType.get_document_connection_types(),
        'issue_connections': ConnectionType.get_issue_connection_types(),
        'task_connections': ConnectionType.get_task_connection_types(),
    }
    with app.db_session_class() as db_session:
        for context_key, types in connection_types.items():
            project[context_key] = (
                ProjectConnection.get_connections_by_project_and_types(
                    db_session, project_uuid, types,
                )
                if types else []
            )
    return project
