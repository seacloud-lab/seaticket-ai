import logging
import json
import time
from abc import abstractmethod
from collections import deque
from seaqa_ai import config
from seaqa_ai.db import init_db_session_class
from seaqa_ai.db.models import ProjectConnection, PortalChatMessages, ChatMessages
from seaqa_ai.utils import uuid_str_to_32_chars, remove_reference_markers, remove_sources_content_and_snippets, get_answer_and_sources
from seaqa_ai.utils.constants import AIScenario, ConnectionType, LLMCallPurpose
from seaqa_ai.utils.llm_api import get_responses_client_by_model_id, STREAM_TEXT_DELTA, STREAM_REASONING_DELTA, STREAM_COMPLETED
from seaqa_ai.utils.llm_api.usage import sum_credit_used
from seaqa_ai.utils.sse import SSE
from seaqa_ai.utils.record import ensure_record_context
from seaqa_ai.utils.tools import OpenAIToolExecutor, SEARCH_TOOL_NAMES
from seaqa_ai.services.chat_service.utils.chat_utils import BasicChatUtils, StreamingChatUtils
from seaqa_ai.services.chat_service.utils.memory import build_memory_from_db, ChatMemory
from seaqa_ai.utils.tools import TestTool, DocumentsSearch, IssuesSearch, TasksSearch, GetRecords
from seaqa_ai.services.chat_service.tools.content_generators import KnowledgeBaseEntryCreator, MarkdownGenerator, TicketCreator
from seaqa_ai.services.chat_service.system_prompts import MAX_STEPS_DISABLE_TOOL_CALLS_PROMPT
from seaqa_ai.services.chat_service.utils import combine_attachments_to_message, \
    strip_content_details_from_attachments, build_chat_system_prompts, build_user_message_content, \
    extract_skill_command_from_message
from seaqa_ai.services.chat_service.utils.callbacker import ChatCallBacker
from seaqa_ai.services.chat_service.utils.portal_citations import prepare_portal_citations
from seaqa_ai.skills.registry import SkillRegistry
from seaqa_ai.skills.tool import LoadExtraSkill

logger = logging.getLogger(__name__)

class BasicChat(object):
    def __init__(self, app):
        self.app = app
        self.db_session_class = init_db_session_class(config.SQLALCHEMY_DATABASE_URI)
        self.search_tools = (
            DocumentsSearch(),
            IssuesSearch(),
            TasksSearch(),
        )
        self.content_generators = (
            MarkdownGenerator(),
            KnowledgeBaseEntryCreator(),
            TicketCreator(),
        )
        self.test_tool = TestTool()
        self.load_extra_skill_tool = LoadExtraSkill()

    def _prepare_chat_memory(self, system_prompts, session_uuid, context):
        history_messages = context.get('history_messages')
        if isinstance(history_messages, list) and history_messages:
            memory = ChatMemory(system_prompts)
            valid_history = [
                {'role': item.get('role'), 'content': item.get('content')}
                for item in history_messages
                if isinstance(item, dict)
                and item.get('role') in ('user', 'assistant')
                and isinstance(item.get('content'), str)
                and item.get('content').strip()
            ]
            if config.CONTEXT_WINDOW_LIMIT and config.CONTEXT_WINDOW_LIMIT > 0:
                valid_history = valid_history[-config.CONTEXT_WINDOW_LIMIT:]
            for item in valid_history:
                memory += item
            return memory
        if session_uuid and not config.DISABLE_CONTEXT:
            try:
                message_model = PortalChatMessages if context.get('is_external_portal') else ChatMessages
                return build_memory_from_db(self.db_session_class, system_prompts, session_uuid, config.CONTEXT_WINDOW_LIMIT, config.CONTEXT_HISTORY_VALID_TIME, message_model=message_model)
            except Exception as e:
                logger.warning(f'Failure to build context: {e}')
        return ChatMemory(system_prompts)

    def _load_connections(self, context):
        project_uuid = uuid_str_to_32_chars(context['project_uuid'])
        connection_ids = context.get('connection_ids')

        doc_types = set(ConnectionType.get_document_connection_types())
        issue_types = set(ConnectionType.get_issue_connection_types())
        task_types = set(ConnectionType.get_task_connection_types())
        if 'document_connections' in context and 'issue_connections' in context and 'task_connections' in context:
            return
        if connection_ids is not None:
            document_connections = []
            issue_connections = []
            task_connections = []
            if connection_ids:
                with self.db_session_class() as db_session:
                    connections = ProjectConnection.get_connections_by_ids(
                        db_session, project_uuid, connection_ids
                    )
                for conn in connections:
                    if conn['type'] in doc_types:
                        document_connections.append(conn)
                    elif conn['type'] in issue_types:
                        issue_connections.append(conn)
                    elif conn['type'] in task_types:
                        task_connections.append(conn)
            context.update({
                'document_connections': document_connections,
                'issue_connections': issue_connections,
                'task_connections': task_connections,
                })
            return

        with self.db_session_class() as db_session:
            context.update({
                'document_connections': ProjectConnection.get_connections_by_project_and_types(db_session, project_uuid, doc_types) if doc_types else [],
                'issue_connections': ProjectConnection.get_connections_by_project_and_types(db_session, project_uuid, issue_types) if issue_types else [],
                'task_connections': ProjectConnection.get_connections_by_project_and_types(db_session, project_uuid, task_types) if task_types else [],
            })

    def _register_tools(self, tool_executor, context):
        self._load_connections(context)
        tool_executor.clean()
        for tool in self.search_tools:
            tool.register(tool_executor, context=context, app=self.app)
        GetRecords().register(tool_executor, context=context, app=self.app)
        if not context.get('is_external_portal'):
            for tool in self.content_generators:
                tool.register(tool_executor, context=context)
        if config.ENABLE_TEST_TOOL:
            self.test_tool.register(tool_executor)
        self.load_extra_skill_tool.register(tool_executor, context=context, app=self.app)

    def _apply_portal_citation_policy(self, answer, sources, context):
        if not context.get('is_external_portal'):
            return answer, sources
        try:
            return prepare_portal_citations(
                answer,
                sources,
                self.app.seadb_service,
                self.db_session_class,
                context.get('project_uuid'),
            )
        except Exception as e:
            logger.exception(f'Failure to prepare portal citations: {e}')
            return remove_reference_markers(answer or ''), []

    def _load_selected_skill(self, tool_executor, memory, context):
        skill_id = context.get('selected_skill_id')
        if not skill_id:
            return

        self.load_extra_skill_tool.register(tool_executor, context=context, app=self.app)
        tool_call = {
            'type': 'function_call',
            'call_id': f'selected_skill_{skill_id}',
            'name': 'load_extra_skill',
            'arguments': json.dumps({'name': skill_id}),
        }
        memory += tool_call
        BasicChatUtils.execute_tool_with_retry(tool_executor, tool_call, ChatCallBacker, memory)

    def __call__(self, message, attachments, context, model):
        tool_executor = OpenAIToolExecutor()
        ensure_record_context(context)
        available_skill_ids = [skill.name for skill in SkillRegistry.available_skills(self.app.seadb_service, context)]
        skill_id, message = extract_skill_command_from_message(message, available_skill_ids)
        context['selected_skill_id'] = skill_id
        context['skill_id'] = None
        self._register_tools(tool_executor, context)
        return self.run(model, tool_executor, message, attachments, context=context, app=self.app)

    @abstractmethod
    def run(self, model, tool_executor, message, attachments, **kwargs):
        raise NotImplementedError(tool_executor, message, attachments, kwargs)

class SyncChat(BasicChat):
    def run(self, model, tool_executor, message, attachments, **kwargs):
        context = kwargs.get('context', {})
        session_uuid = context.get('session_uuid')
        project_prompt = context.get('project_prompt', '')
        llm_client = get_responses_client_by_model_id(self.app.data_logger, model)

        user_raw_message = combine_attachments_to_message(attachments, message)
        user_message_content = build_user_message_content(attachments, message)

        system_prompts = build_chat_system_prompts(
            project_prompt=project_prompt,
            is_external_portal=context.get('is_external_portal', False),
            portal_chat_prompt=context.get('portal_chat_prompt', ''),
            context=context,
            seadb_service=self.app.seadb_service,
        )
        memory = self._prepare_chat_memory(system_prompts, session_uuid, context)

        tool_executor.thought_process.set_task(system_prompts, user_raw_message, message, strip_content_details_from_attachments(attachments))
        tool_executor.thought_process.context = memory.context_thought_process

        memory += {
            'role': 'user',
            'content': user_message_content
        }
        self._load_selected_skill(tool_executor, memory, context)

        current_step = 0
        has_inserter_max_step_prompt = False
        # Track token usage and credit directly in SyncChat so evaluation telemetry works
        # even when THOUGHT_PROCESS_ENABLED is False (the default).
        eval_token_usage = {
            'input_tokens': 0,
            'cached_tokens': 0,
            'output_tokens': 0,
            'total_tokens': 0,
            'credit_used': 0,
        }
        eval_usage_complete = True
        while current_step < config.MAX_STEPS:
            current_step += 1
            self._register_tools(tool_executor, context)
            result = None
            llm_message = None
            completion_retries = []
            for current_retry in range(config.COMPLETION_MAX_RETRIES + 1):
                result = None
                llm_message = None
                time_begin = time.time()
                response_token_usage = {}
                try:
                    completion_kwargs, has_inserter_max_step_prompt = BasicChatUtils.build_completion_kwargs(
                        memory, context, tool_executor, current_step, has_inserter_max_step_prompt, MAX_STEPS_DISABLE_TOOL_CALLS_PROMPT
                    )

                    result = llm_client.responses(
                        purpose=LLMCallPurpose.CHAT_STEP,
                        log_fields={'step': current_step, 'retry': current_retry or None},
                        **completion_kwargs
                    )
                    response_token_usage = result.usage
                    has_usage = isinstance(response_token_usage, dict) and (
                        response_token_usage.get('input_tokens') is not None
                        and response_token_usage.get('output_tokens') is not None
                    )
                    if has_usage:
                        input_tokens = int(response_token_usage['input_tokens'])
                        output_tokens = int(response_token_usage['output_tokens'])
                        total_tokens = (
                            int(response_token_usage['total_tokens'])
                            if response_token_usage.get('total_tokens') is not None
                            else input_tokens + output_tokens
                        )
                        step_usage = {
                            'input_tokens': input_tokens,
                            'cached_tokens': int(response_token_usage.get('cached_tokens') or 0),
                            'output_tokens': output_tokens,
                            'total_tokens': total_tokens,
                        }
                        step_usage['credit_used'] = llm_client.get_credit_used(step_usage)
                        for key in ('input_tokens', 'cached_tokens', 'output_tokens', 'total_tokens'):
                            eval_token_usage[key] += step_usage[key]
                        eval_token_usage['credit_used'] = sum_credit_used(eval_token_usage, step_usage)
                    else:
                        eval_usage_complete = False
                    llm_message = result
                    if llm_message.tool_calls and current_step >= config.MAX_STEPS:
                        time_usage = time.time() - time_begin
                        completion_retries.append(BasicChatUtils.build_completion_retry_entry(
                            current_step,
                            current_retry,
                            'tool_calls_at_max_steps',
                            time_usage,
                            token_usage=response_token_usage,
                            error='Invalid response: cannot return tool_calls at max steps'
                        ))
                        logger.warning(
                            'Sync completion returned tool_calls at max steps. model=%s session_uuid=%s project_uuid=%s step=%s retry=%s max_retries=%s max_steps=%s tool_calls=%s',
                            model,
                            session_uuid,
                            context.get('project_uuid'),
                            current_step,
                            current_retry,
                            config.COMPLETION_MAX_RETRIES,
                            config.MAX_STEPS,
                            json.dumps(llm_message.tool_calls, ensure_ascii=True, default=str)
                        )
                        if current_retry < config.COMPLETION_MAX_RETRIES:
                            time.sleep(config.COMPLETION_RETRY_INTERVAL)
                            continue
                        tool_executor.thought_process.set_final_answer('', current_step >= config.MAX_STEPS, response_token_usage, time_usage, retry=completion_retries)
                        raise AssertionError('Invalid response: cannot return tool_calls at max steps')
                    break
                except AssertionError:
                    raise
                except Exception as e:
                    time_usage = time.time() - time_begin
                    completion_retries.append(BasicChatUtils.build_completion_retry_entry(
                        current_step,
                        current_retry,
                        'completion_error',
                        time_usage,
                        token_usage=response_token_usage,
                        error=repr(e)
                    ))
                    logger.exception(f'Completion failure at step {current_step}: {e}')
                    if current_retry < config.COMPLETION_MAX_RETRIES:
                        time.sleep(config.COMPLETION_RETRY_INTERVAL)
                        continue
                    tool_executor.thought_process.set_final_answer('', current_step >= config.MAX_STEPS, response_token_usage, time_usage, retry=completion_retries)

            if llm_message is None:
                raise AssertionError('Invalid AI responses')

            # action step
            if llm_message.tool_calls:
                memory += llm_message.tool_calls
                tool_executor.thought_process.add_tool_calls_group()
                if completion_retries:
                    tool_executor.thought_process.set_last_group_completion_retry(completion_retries)
                for tool_call_id, tool_call in enumerate(llm_message.tool_calls):
                    if tool_call_id < config.MAX_TOOL_CALLS_PER_RESPONSE:
                        BasicChatUtils.execute_tool_with_retry(
                            tool_executor, tool_call, ChatCallBacker, memory,
                            log_fields={'step': current_step},
                        )
                    else:
                        BasicChatUtils.record_skipped_tool_call(
                            tool_executor, tool_call, memory, log_fields={'step': current_step},
                        )
                tool_executor.thought_process.update_last_group_tokens_usage(result.usage)
                tool_executor.thought_process.set_last_group_time_usage(time.time() - time_begin)

            # final answer
            else:
                content = llm_message.content
                tool_executor.thought_process.set_final_answer(
                    content,
                    current_step >= config.MAX_STEPS,
                    result.usage,
                    time.time() - time_begin,
                    retry=completion_retries if completion_retries else None
                )

                # filter invalid references
                answer, sources = get_answer_and_sources(context.get('reference_pool'), content)
                answer, sources = self._apply_portal_citation_policy(answer, sources, context)

                tp_details = tool_executor.thought_process.details
                response_payload = {
                    'answer': answer,
                    # External portal responses intentionally omit thought_process so internal
                    # prompts, tool traces, and non-public reasoning are never exposed to portal users.
                    'thought_process': {} if context.get('is_external_portal') else tp_details,
                    'sources': remove_sources_content_and_snippets(sources),
                }
                # For trusted evaluation requests (authenticated via internal JWT with scenario="evaluation"),
                # attach minimal structured telemetry (read records, token usage, steps) separately from
                # thought_process. Accumulating tokens/steps directly in SyncChat keeps telemetry available
                # even when THOUGHT_PROCESS_ENABLED is False (default), without leaking thought_process to
                # normal portal traffic.
                if context.get('scenario') == AIScenario.EVALUATION.value:
                    observations = context.get('record_observations')
                    read_records = observations.reported_identities if observations is not None else []
                    tool_usage = tool_executor.pop_token_usage()
                    if eval_usage_complete:
                        eval_token_usage['credit_used'] = sum_credit_used(eval_token_usage, tool_usage)
                        for key in ('input_tokens', 'cached_tokens', 'output_tokens', 'total_tokens'):
                            eval_token_usage[key] += tool_usage.get(key, 0)
                        reported_usage = eval_token_usage
                    else:
                        reported_usage = None
                    response_payload['eval_stats'] = {
                        'model': getattr(llm_client, 'model', None) or model,
                        'read_records': read_records,
                        'token_usage': reported_usage,
                        'steps': current_step,
                    }
                return response_payload
        raise AssertionError('Invalid AI responses led to unexpected steps.')

class StreamingChat(BasicChat):
    def run(self, model, tool_executor, message, attachments, **kwargs):
        try:
            context = kwargs.get('context', {})
            session_uuid = context.get('session_uuid')
            project_prompt = context.get('project_prompt', '')
            llm_client = get_responses_client_by_model_id(self.app.data_logger, model)
            yield SSE.status('Preparing', 'Initializing user input')

            user_raw_message = combine_attachments_to_message(attachments, message)
            user_message_content = build_user_message_content(attachments, message)

            system_prompts = build_chat_system_prompts(
                project_prompt=project_prompt,
                is_external_portal=context.get('is_external_portal', False),
                portal_chat_prompt=context.get('portal_chat_prompt', ''),
                context=context,
                seadb_service=self.app.seadb_service,
            )
            memory = self._prepare_chat_memory(system_prompts, session_uuid, context)

            tool_executor.thought_process.set_task(system_prompts, user_raw_message, message, strip_content_details_from_attachments(attachments))
            tool_executor.thought_process.context = memory.context_thought_process

            memory += {
                'role': 'user',
                'content': user_message_content
            }
            self._load_selected_skill(tool_executor, memory, context)

            current_step = 0
            current_retry = 0
            completion_retries = []
            has_inserter_max_step_prompt = False
            while current_step < config.MAX_STEPS:
                current_step += 1
                self._register_tools(tool_executor, context)
                detail = f'step {current_step}'
                if current_retry:
                    detail += f', retrying {current_retry}'
                yield SSE.status('LLM Reasoning', detail)
                time_begin = time.time()
                token_usage = {}
                try:
                    completion_kwargs, has_inserter_max_step_prompt = StreamingChatUtils.build_completion_kwargs(
                        memory, context, tool_executor, current_step, has_inserter_max_step_prompt, MAX_STEPS_DISABLE_TOOL_CALLS_PROMPT
                    )
                    response_stream = llm_client.responses_stream(
                        purpose=LLMCallPurpose.CHAT_STEP,
                        log_fields={'step': current_step, 'retry': current_retry or None},
                        **completion_kwargs
                    )
                except Exception as e:
                    time_usage = time.time() - time_begin
                    completion_retries.append(StreamingChatUtils.build_completion_retry_entry(
                        current_step,
                        current_retry,
                        'completion_error',
                        time_usage,
                        token_usage=token_usage,
                        error=repr(e)
                    ))
                    logger.exception(f'Streaming completion failure at step {current_step}: {e}')
                    if current_retry < config.COMPLETION_MAX_RETRIES:
                        current_retry += 1
                        current_step -= 1
                        time.sleep(config.COMPLETION_RETRY_INTERVAL)
                        continue
                    tool_executor.thought_process.set_final_answer('', current_step >= config.MAX_STEPS, token_usage, time_usage, retry=completion_retries)
                    raise

                tool_calls = []
                content = ""
                result = None
                has_yield_answering_status = False
                recent_chunks = deque(maxlen=10)

                try:
                    for kind, payload in response_stream:
                        if kind == STREAM_TEXT_DELTA:
                            recent_chunks.append({'text_delta': payload})
                            if not has_yield_answering_status:
                                yield SSE.status('Answering')
                                has_yield_answering_status = True
                            yield SSE.answer(payload)
                            content += payload
                        elif kind == STREAM_REASONING_DELTA:
                            recent_chunks.append({'reasoning_delta': payload})
                        elif kind == STREAM_COMPLETED:
                            result = payload
                            recent_chunks.append({'completed': True})

                    if result is not None:
                        tool_calls = result.tool_calls
                        if result.content:
                            content = result.content
                        if result.usage:
                            token_usage = result.usage
                            llm_client.logger_usage(token_usage, context)
                except Exception as e:
                    if tool_calls or content:
                        raise AssertionError('Cannot deal with invalid response')
                    time_usage = time.time() - time_begin
                    completion_retries.append(StreamingChatUtils.build_completion_retry_entry(
                        current_step,
                        current_retry,
                        'completion_error',
                        time_usage,
                        token_usage=token_usage,
                        error=repr(e)
                    ))
                    logger.exception(f'Streaming completion chunk failure at step {current_step}: {e}')
                    if current_retry < config.COMPLETION_MAX_RETRIES:
                        current_retry += 1
                        current_step -= 1
                        time.sleep(config.COMPLETION_RETRY_INTERVAL)
                        continue
                    tool_executor.thought_process.set_final_answer('', current_step >= config.MAX_STEPS, token_usage, time_usage, retry=completion_retries)
                    raise

                if not tool_calls and not content:
                    time_usage = time.time() - time_begin
                    completion_retries.append({
                        **StreamingChatUtils.build_completion_retry_entry(
                            current_step,
                            current_retry,
                            'empty_visible_output',
                            time_usage,
                            token_usage=token_usage,
                            error='Invalid response from LLM, at least one of keys tool_calls or content must be visible'
                        )
                    })
                    if token_usage:
                        logger.warning(
                            'Streaming completion returned usage without visible output. model=%s session_uuid=%s project_uuid=%s step=%s retry=%s max_retries=%s recent_chunks=%s',
                            model,
                            session_uuid,
                            context.get('project_uuid'),
                            current_step,
                            current_retry,
                            config.COMPLETION_MAX_RETRIES,
                            json.dumps(list(recent_chunks), ensure_ascii=True, default=str)
                        )
                    if current_retry < config.COMPLETION_MAX_RETRIES:
                        current_retry += 1
                        current_step -= 1
                        time.sleep(config.COMPLETION_RETRY_INTERVAL)
                        continue
                    tool_executor.thought_process.set_final_answer(
                        '',
                        current_step >= config.MAX_STEPS,
                        token_usage,
                        time_usage,
                        retry=completion_retries
                    )
                    raise AssertionError(
                        'Streaming completion returned no visible output after retries. '
                        f'step={current_step} retries={current_retry}/{config.COMPLETION_MAX_RETRIES} '
                    )

                # action step
                if tool_calls:
                    if current_step >= config.MAX_STEPS:
                        time_usage = time.time() - time_begin
                        completion_retries.append(StreamingChatUtils.build_completion_retry_entry(
                            current_step,
                            current_retry,
                            'tool_calls_at_max_steps',
                            time_usage,
                            token_usage=token_usage,
                            error='Invalid response: cannot return tool_calls at max steps'
                        ))
                        logger.warning(
                            'Streaming completion returned tool_calls at max steps. model=%s session_uuid=%s project_uuid=%s step=%s retry=%s max_retries=%s max_steps=%s tool_calls=%s recent_chunks=%s',
                            model,
                            session_uuid,
                            context.get('project_uuid'),
                            current_step,
                            current_retry,
                            config.COMPLETION_MAX_RETRIES,
                            config.MAX_STEPS,
                            json.dumps(tool_calls, ensure_ascii=True, default=str),
                            json.dumps(list(recent_chunks), ensure_ascii=True, default=str)
                        )
                        if current_retry < config.COMPLETION_MAX_RETRIES:
                            current_retry += 1
                            current_step -= 1
                            time.sleep(config.COMPLETION_RETRY_INTERVAL)
                            continue
                        tool_executor.thought_process.set_final_answer('', current_step >= config.MAX_STEPS, token_usage, time_usage, retry=completion_retries)
                        raise AssertionError('Invalid response: cannot return tool_calls at max steps')
                    current_retry = 0
                    has_search_tool = False

                    memory += tool_calls
                    tool_executor.thought_process.add_tool_calls_group()
                    if completion_retries:
                        tool_executor.thought_process.set_last_group_completion_retry(completion_retries)
                    tool_calls_num = len(tool_calls)
                    for tool_call_id, tool_call in enumerate(tool_calls):
                        tool_name = tool_call.get('name', '')
                        if tool_call_id < config.MAX_TOOL_CALLS_PER_RESPONSE:
                            if tool_name in SEARCH_TOOL_NAMES:
                                has_search_tool = True
                            yield from StreamingChatUtils.execute_tool_with_retry(
                                tool_executor,
                                tool_call,
                                ChatCallBacker,
                                memory,
                                tool_call_id,
                                tool_calls_num,
                                log_fields={'step': current_step},
                            )
                        else:
                            yield from StreamingChatUtils.record_skipped_tool_call(
                                tool_executor,
                                tool_call,
                                memory,
                                tool_call_id,
                                tool_calls_num,
                                log_fields={'step': current_step},
                            )
                    tool_executor.thought_process.update_last_group_tokens_usage(token_usage)
                    tool_executor.thought_process.set_last_group_time_usage(time.time() - time_begin)
                    completion_retries = []

                    found_records = len(context.get('reference_pool') or ())
                    if has_search_tool and found_records:
                        yield SSE.search_found(found_records)

                # final answer
                else:
                    current_retry = 0
                    tool_executor.thought_process.set_final_answer(
                        content,
                        current_step >= config.MAX_STEPS,
                        token_usage,
                        time.time() - time_begin,
                        retry=completion_retries if completion_retries else None
                    )
                    completion_retries = []

                    # filter invalid references
                    answer, sources = get_answer_and_sources(context.get('reference_pool'), content)
                    answer, sources = self._apply_portal_citation_policy(answer, sources, context)

                    thought_process = {} if context.get('is_external_portal') else tool_executor.thought_process.details
                    yield SSE.results(answer, remove_sources_content_and_snippets(sources), thought_process)
                    yield SSE.done()
                    break
        except Exception as e:
            logger.exception(f'Streaming run AI failure: {e}')
            if context.get('stream_error_events'):
                yield SSE.error('upstream_unavailable')
                yield SSE.done()
                return
            error_msg = repr(e)
            try:
                thought_process = {} if context.get('is_external_portal') else tool_executor.thought_process.details
                yield SSE.results('There is an issue with the AI server or web server (LLM or internal server error), please try again later', [], thought_process)
            except:
                yield SSE.error(error_msg)
            yield SSE.done()
