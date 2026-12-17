"""Deterministic multi-phase workflow for one typed agent task."""
import json
import logging
import threading

from seaqa_ai.agent.models import AgentTask
from seaqa_ai.agent.agent_service.constants import (
    LINKED_TICKET_TRACE_EVENT_TYPES,
    REQUIRED_LINKED_TICKET_TRACE_EVENT_TYPES,
)
from seaqa_ai.agent.agent_service.phase_promoters import AgentPhasePromoter
from seaqa_ai.utils.record import read_record
from seaqa_ai.utils.record.identity import record_key
from seaqa_ai.agent.utils.react.tracer import AgentReACTTracer
from seaqa_ai.seadb_models import SchemaTables
from seaqa_ai.utils import now_iso
from seaqa_ai.utils.constants import LANGUAGE
from seaqa_ai.config import LLM_MODEL_ID_MODELS_MAP
from seaqa_ai.utils.llm_api import get_responses_client_by_model_id


logger = logging.getLogger(__name__)


class MissingRequiredLinkedTicket(Exception):
    """A trigger that requires a linked Ticket has none."""


class AgentService:
    """Execute one task through the deterministic phase workflow."""

    def __init__(self, app, project):
        self.app = app
        self.project = project

    ##### Agent running #####
    def run(
        self,
        task: AgentTask,
        *,
        model_override=None,
        skip_records=None,
        scenario=None,
        trigger_auto_actions=False,
    ) -> dict:
        run_id = None
        tracer = None
        traces_flushed = False
        try:
            context = self._build_context(task)
            if scenario is not None:
                context['scenario'] = scenario
            if self.project.get('org_id') is not None and 'org_id' not in context:
                context['org_id'] = self.project.get('org_id')

            # AgentPhasePromoter._start_analysis() automatically excludes the
            # triggering record itself (e.g. a temporary truncated copy with
            # _pk=999) from search results, but cannot know about the original
            # full historical record already indexed in the sandbox corpus under
            # a different _pk (e.g. _pk=100, containing later human replies), or
            # other downstream records created after the event (such as a linked
            # ticket or KB article derived from it). `skip_records` accepts a
            # list so evaluation callers can exclude all such records at once to
            # prevent answer leakage during replay.
            skips = [
                record_key(rec['source_type'], rec.get('connection_id'), int(rec['record_id']))
                for rec in (skip_records or [])
                if isinstance(rec, dict) and rec.get('source_type') and rec.get('record_id') is not None
            ]
            if skips:
                context['skip_search_record_hashes'] = list(dict.fromkeys(skips))

            trigger_record = read_record(
                source_type=task.trigger_event.source_type,
                connection_id=task.trigger_event.connection_id,
                record_id=task.trigger_event.record_id,
                project_uuid=task.project_uuid,
                app=self.app,
                context=context,
            )

            tracer, trace_context = self._build_trace_context(
                task, context, trigger_record,
            )
            context.update(trace_context)

            run_id = self._create_run_record(
                task,
                owner_source_type=trace_context.get('source_type', ''),
                owner_source_id=trace_context.get('source_id', ''),
                owner_source_title=trace_context.get('source_title', ''),
                trigger_source_type=trace_context.get('trigger_source_type', ''),
                trigger_source_id=trace_context.get('trigger_source_id', ''),
                trigger_source_title=trace_context.get('trigger_source_title', ''),
            )
            context['run_id'] = run_id

            settings = self.project.get('settings') or {}
            agent_settings = settings.get('agent') or {}
            if not isinstance(agent_settings, dict):
                agent_settings = {}
            ticket_rules = agent_settings.get('ticket_rules') or ''
            if not isinstance(ticket_rules, str) or trace_context.get('source_type') != 'ticket':
                ticket_rules = ''

            if model_override and model_override not in LLM_MODEL_ID_MODELS_MAP:
                raise ValueError(
                    f'Unknown model override {model_override!r}. '
                    f'Available models: {sorted(LLM_MODEL_ID_MODELS_MAP.keys())}'
                )

            effective_model = model_override or agent_settings.get('model')
            responses_client = get_responses_client_by_model_id(
                self.app.data_logger,
                effective_model,
            )
            resolved_model = getattr(responses_client, 'model_id', None) or effective_model

            promoter = AgentPhasePromoter(
                self.app,
                task,
                responses_client,
                tracer,
                context,
                project_prompt=settings.get('prompt', ''),
                ticket_rules=ticket_rules,
            )
            promoter.start()

            flush_result = tracer.flush()
            if not flush_result.get('succeeded'):
                raise RuntimeError('Failed to persist agent actions for this run.')
            traces_flushed = True

            self._finalize_run_record(
                task,
                run_id,
                status='completed',
                suggestions_status=flush_result.get('suggestions_status', 'none'),
            )
            if trigger_auto_actions:
                pending_suggestion_action_ids = flush_result.get('pending_suggestion_action_ids', [])
                threading.Thread(
                    target=self._trigger_auto_actions,
                    args=(task.project_uuid, pending_suggestion_action_ids),
                    name='agent_auto_actions',
                    daemon=True,
                ).start()

            return {
                'status': 'completed',
                'run_id': run_id,
                'model': resolved_model,
                'phases': promoter.result,
            }

        except MissingRequiredLinkedTicket as error:
            logger.warning(
                'Skipping agent task without required linked ticket: '
                'task_id=%s trigger=%s:%s event_type=%s',
                task.task_id,
                task.trigger_event.source_type,
                task.trigger_event.record_id,
                task.trigger_event.event_type,
            )
            return {
                'status': 'skipped',
                'reason': 'missing_required_linked_ticket',
                'error_msg': str(error),
            }
        except Exception as error:
            if run_id is not None:
                self._finalize_run_record(
                    task,
                    run_id,
                    status='failed',
                    error_message=str(error)[:1000],
                    suggestions_status='failed',
                )
            logger.exception(
                'Agent task failed: task_id=%s project=%s trigger=%s:%s',
                task.task_id,
                task.project_uuid,
                task.trigger_event.source_type,
                task.trigger_event.record_id,
            )
            raise
        finally:
            if tracer is not None and not traces_flushed:
                tracer.flush()

    def _trigger_auto_actions(self, project_uuid, action_ids):
        if not action_ids or self.app.seaqa_web_api is None:
            return
        try:
            self.app.seaqa_web_api.execute_auto_actions(
                project_uuid=project_uuid,
                action_ids=action_ids,
            )
        except Exception:
            logger.warning(
                'Failed to trigger auto actions %s for project %s. '
                'Actions remain pending for manual confirmation.',
                action_ids,
                project_uuid,
                exc_info=True,
            )

    ##### Agent context #####
    def _build_context(self, task):
        settings = self.project.get('settings') or {}
        lang = settings.get('lang') or 'en'
        skills_settings = settings.get('skills') or {}
        if not isinstance(skills_settings, dict):
            skills_settings = {}
        disabled_builtin_skills = skills_settings.get('disabled_builtins') or []
        if not isinstance(disabled_builtin_skills, list):
            disabled_builtin_skills = []
        return {
            'project_uuid': task.project_uuid,
            'task_id': task.task_id,
            'target_language': LANGUAGE.get(lang, 'English'),
            'triggering_event': task.trigger_event.event,
            'document_connections': self.project.get('document_connections', []),
            'issue_connections': self.project.get('issue_connections', []),
            'task_connections': self.project.get('task_connections', []),
            'disabled_builtin_skills': disabled_builtin_skills,
        }

    @staticmethod
    def _source_id(connection_id, record_id):
        return record_id if connection_id is None else f'{connection_id}_{record_id}'

    def _build_trace_context(self, task, context, trigger_record):
        if task.trigger_event.event_type in LINKED_TICKET_TRACE_EVENT_TYPES:
            linked_ticket_id = trigger_record.get('linked_ticket')
            if linked_ticket_id:
                try:
                    linked_ticket_record = read_record(
                        source_type='ticket',
                        connection_id=None,
                        record_id=linked_ticket_id,
                        project_uuid=task.project_uuid,
                        app=self.app,
                        context=context,
                    )
                except Exception:
                    logger.warning(
                        'Failed to load linked ticket %s for %s:%s; using the triggering record.',
                        linked_ticket_id,
                        task.trigger_event.source_type,
                        task.trigger_event.record_id,
                        exc_info=True,
                    )
                else:
                    return self._build_linked_ticket_trace_context(
                        task, trigger_record, linked_ticket_record,
                    )
            elif task.trigger_event.event_type in REQUIRED_LINKED_TICKET_TRACE_EVENT_TYPES:
                raise MissingRequiredLinkedTicket
        return self._build_trigger_trace_context(task, trigger_record)

    def _build_trigger_trace_context(self, task, trigger_record):
        trigger = task.trigger_event
        source_id = self._source_id(trigger.connection_id, trigger.record_id)
        source_title = trigger_record.get('title', '')
        return self._new_tracer(task), {
            'source_type': trigger.source_type,
            'source_id': source_id,
            'source_title': source_title,
            'trigger_source_type': trigger.source_type,
            'trigger_source_id': source_id,
            'trigger_source_title': source_title,
            'trigger_record': trigger_record,
        }

    def _build_linked_ticket_trace_context(self, task, trigger_record, linked_ticket_record):
        trigger = task.trigger_event
        trigger_source_id = self._source_id(trigger.connection_id, trigger.record_id)
        trigger_source_title = trigger_record.get('title', '')
        linked_ticket_id = int(linked_ticket_record['_pk'])
        linked_ticket_identity = {
            'source_type': 'ticket',
            'connection_id': None,
            'record_id': linked_ticket_id,
        }
        linked_ticket_title = linked_ticket_record.get('title', '')
        return self._new_tracer(task), {
            'source_type': 'ticket',
            'source_id': linked_ticket_id,
            'source_title': linked_ticket_title,
            'trigger_source_type': trigger.source_type,
            'trigger_source_id': trigger_source_id,
            'trigger_source_title': trigger_source_title,
            'trigger_record': trigger_record,
            'linked_ticket_record': linked_ticket_record,
            'linked_ticket_identity': linked_ticket_identity,
        }

    ##### Tracer & SeaDB record OP #####
    def _new_tracer(self, task):
        return AgentReACTTracer(
            task.project_uuid,
            self.app.seadb_service,
        )

    def _create_run_record(
        self,
        task,
        *,
        owner_source_type,
        owner_source_id,
        owner_source_title,
        trigger_source_type,
        trigger_source_id,
        trigger_source_title,
    ):
        event = dict(task.trigger_event.event)
        for value_key in ('old_value', 'new_value'):
            value = event.get(value_key)
            if isinstance(value, dict):
                stripped = {
                    key: field_value for key, field_value in value.items() if key != 'content'
                }
                if stripped:
                    event[value_key] = stripped
                else:
                    event.pop(value_key, None)
            elif value is None:
                event.pop(value_key, None)
        # The record that the triggering event fired on. When the run is owned by
        # a linked ticket this differs from owner_source_* and lets the UI jump
        # to the actual source record (e.g. the GitHub issue, not the ticket).
        event['trigger_source'] = {
            'type': trigger_source_type or '',
            'id': str(trigger_source_id) if trigger_source_id is not None else '',
            'title': trigger_source_title or '',
        }
        response = self.app.seadb_service.insert_rows(
            task.project_uuid,
            SchemaTables.AGENT_RUNS.table_name(),
            [{
                'status': 'running',
                'owner_source_type': owner_source_type,
                'owner_source_id': str(owner_source_id) if owner_source_id is not None else '',
                'owner_source_title': owner_source_title or '',
                'suggestions_status': '',
                'started_at': now_iso(),
                'event': json.dumps(event, ensure_ascii=False),
            }],
        )
        pks = response.get('pks', [])
        if len(pks) != 1:
            raise RuntimeError(f'Expected one agent run record, received {len(pks)}')
        return pks[0]

    def _finalize_run_record(
        self,
        task,
        run_id,
        *,
        status,
        error_message='',
        suggestions_status='',
    ):
        self.app.seadb_service.update_rows(
            task.project_uuid,
            SchemaTables.AGENT_RUNS.table_name(),
            [{'pk': run_id, 'row': {
                'status': status,
                'finished_at': now_iso(),
                'error_message': error_message,
                'suggestions_status': suggestions_status,
            }}],
        )
        if status == 'completed' and task.trigger_event.source_type == 'ticket':
            self.app.seadb_service.update_rows(
                task.project_uuid,
                SchemaTables.TICKETS.table_name(),
                [{'pk': task.trigger_event.record_id, 'row': {
                    'last_agent_processed_at': now_iso(),
                }}],
            )
