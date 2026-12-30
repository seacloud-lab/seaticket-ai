import json
import logging
import json_repair
import time
from copy import copy
from seaqa_ai.config import AI_UTILS_TIER, SQLALCHEMY_DATABASE_URI
from seaqa_ai.db import init_db_session_class
from seaqa_ai.services.ai_services.prompts import AI_UTILS_PROMPTS_MAP, UserContentPrompts, GENERATE_SUMMARY_PROMPTS_MAP
from seaqa_ai.services.ai_services.schemas import SCHEMAS_MAP
from seaqa_ai.utils import convert_to_json_code_block, uuid_str_to_32_chars
from seaqa_ai.utils import gen_completion_format
from seaqa_ai.utils.constants import ExtraSourceType, MODEL_REASONING_TIER, LANGUAGE, LLMCallPurpose
from seaqa_ai.utils.llm_api import BasicLLMAPI, get_completion_client_by_model_tier
from seaqa_ai.utils.seaqa_db import SeaqaDB
from seaqa_ai.services.ai_services.utils.search import search_records_to_map, get_title_and_ai_summary_of_search_results, get_search_result_metadata
from seaqa_ai.services.chat_service.utils.callbacker import ChatCallBacker
from seaqa_ai.seadb_models.models import SchemaTables
from seaqa_ai.skills.registry import SkillRegistry

logger = logging.getLogger(__name__)

class AIServices:
    def __init__(self, app):
        self.app = app
        self.db_session_class = init_db_session_class(SQLALCHEMY_DATABASE_URI)
        self.seaqa_db = SeaqaDB(self.db_session_class)

    def _get_project_target_language(self, project_uuid):
        lang = 'en'
        if not project_uuid:
            return LANGUAGE.get(lang, 'English')

        try:
            project_settings = self.seaqa_db.get_project_settings_by_project_uuid(project_uuid)
            settings = json.loads(project_settings) if project_settings else {}
            lang = settings.get('lang') or lang
        except Exception as e:
            logger.warning(
                "Failed to load/parse project settings, fallback to default language. error: %s", e)

        return LANGUAGE.get(lang, 'English')

    def validate_chat_input(self, query, attachments, context):
        context = context or {}
        is_external_portal = context.get('is_external_portal', False)
        available_tools = SkillRegistry.available_tool_names({
            'is_external_portal': is_external_portal,
        })
        messages = [
            {
                'role': 'system',
                'content': AI_UTILS_PROMPTS_MAP['validate_chat_input'],
            },
            {
                'role': 'user',
                'content': UserContentPrompts.validate_chat_input(
                    query,
                    attachments=attachments,
                    project_prompt=context.get('project_prompt', ''),
                    portal_chat_prompt=context.get('portal_chat_prompt', ''),
                    is_external_portal=is_external_portal,
                    available_tools=available_tools,
                ),
            },
        ]
        images = [
            {
                'type': 'image_url',
                'image_url': {
                    'url': f"data:{attachment['mime_type']};base64,{attachment['data']}",
                },
            }
            for attachment in attachments
            if isinstance(attachment, dict)
            and attachment.get('type') == 'image'
            and attachment.get('mime_type')
            and attachment.get('data')
        ]
        if images:
            messages[1]['content'] = [
                {'type': 'text', 'text': messages[1]['content']},
                *images,
            ]
        llm_client = get_completion_client_by_model_tier(
            self.app.data_logger,
            AI_UTILS_TIER.get('validate_chat_input', MODEL_REASONING_TIER.LOW.value),
        )
        response = llm_client.completion(
            purpose=LLMCallPurpose.VALIDATE_CHAT_INPUT,
            messages=messages,
            context=context,
            response_format=gen_completion_format(
                SCHEMAS_MAP['validate_chat_input'], 'validate_chat_input'
            ),
        ).choices[0].message.content

        result = json_repair.loads(response, strict=True)
        valid = result.get('valid')
        reason = result.get('reason')
        if not isinstance(valid, bool) or not isinstance(reason, str):
            raise ValueError('Invalid chat input validation result')
        reason = reason.strip()
        if not valid and not reason:
            raise ValueError('Rejected chat input validation result must have a reason')
        return {
            'valid': valid,
            'reason': reason,
        }

    @staticmethod
    def _empty_generated_ticket():
        return {
            'title': '',
            'description': '',
            'type': '',
            'priority': 0,
            'tags': [],
        }

    def get_ticket_field_context(self, project_uuid):
        field_context = {'type_options': [], 'tags': []}
        if not project_uuid:
            return field_context

        try:
            metadata = self.app.seadb_service.get_base_metadata(project_uuid) or {}
            table_name = SchemaTables.TICKETS.table_name()
            table_meta = next(
                (
                    table for table in metadata.get('tables', [])
                    if table.get('name') == table_name
                ),
                None,
            )
            type_column_name = SchemaTables.TICKETS.column.type.name
            type_column = next(
                (
                    column for column in (table_meta or {}).get('columns', [])
                    if column.get('name') == type_column_name
                ),
                None,
            )
            type_options = []
            seen_type_names = set()
            for option in ((type_column or {}).get('data') or {}).get('options') or []:
                name = str(option.get('name') or '').strip()
                option_id = str(option.get('id') or '').strip()
                name_key = name.casefold()
                if not name or not option_id or name_key in seen_type_names:
                    continue
                seen_type_names.add(name_key)
                type_options.append({'id': option_id, 'name': name})
            field_context['type_options'] = type_options
        except Exception as e:
            logger.warning('Failed to load ticket type options. error: %s', e)

        try:
            tag_table = SchemaTables.TAG.table_name()
            name_column = SchemaTables.TAG.column.name.name
            description_column = SchemaTables.TAG.column.description.name
            sql = (
                f"SELECT `_pk`, `{name_column}`, `{description_column}` "
                f"FROM `{tag_table}` LIMIT 0, 500"
            )
            rows = (
                self.app.seadb_service.query_rows(project_uuid, sql, convert_keys=True) or {}
            ).get('results') or []
            tags = []
            seen_tag_names = set()
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get(name_column) or '').strip()
                name_key = name.casefold()
                try:
                    tag_id = int(row.get('_pk'))
                except (TypeError, ValueError):
                    continue
                if not name or name_key in seen_tag_names:
                    continue
                seen_tag_names.add(name_key)
                tags.append({
                    'id': tag_id,
                    'name': name,
                    'description': str(row.get(description_column) or '').strip(),
                })
            field_context['tags'] = tags
        except Exception as e:
            logger.warning('Failed to load ticket tags. error: %s', e)

        return field_context

    @staticmethod
    def _normalize_generated_ticket(result, field_context):
        result = result if isinstance(result, dict) else {}
        field_context = field_context or {}
        type_name = str(result.get('type') or '').strip().casefold()
        type_id = ''
        if type_name:
            for option in field_context.get('type_options') or []:
                if str(option.get('name') or '').strip().casefold() == type_name:
                    type_id = str(option.get('id') or '').strip()
                    break

        tags_by_name = {}
        for tag in field_context.get('tags') or []:
            name_key = str(tag.get('name') or '').strip().casefold()
            if name_key and name_key not in tags_by_name:
                tags_by_name[name_key] = tag.get('id')
        tag_ids = []
        seen_tag_ids = set()
        raw_tags = result.get('tags') if isinstance(result.get('tags'), list) else []
        for raw_tag in raw_tags:
            tag_id = tags_by_name.get(str(raw_tag or '').strip().casefold())
            if not isinstance(tag_id, int) or isinstance(tag_id, bool) or tag_id in seen_tag_ids:
                continue
            seen_tag_ids.add(tag_id)
            tag_ids.append(tag_id)

        raw_priority = result.get('priority')
        try:
            if isinstance(raw_priority, bool):
                raise ValueError
            priority = int(raw_priority)
        except (TypeError, ValueError):
            priority = 0
        priority = min(4, max(0, priority))

        return {
            'title': str(result.get('title') or '').strip(),
            'description': str(result.get('description') or '').strip(),
            'type': type_id,
            'priority': priority,
            'tags': tag_ids,
        }

    def gen_ticket_from_record(self, record_detail, context, *, record_token_usage=None):
        """
        Generate a ticket draft from the input record.
        type is a tickets type option id and tags are tag row ids.
        """
        try:
            context = context or {}
            project_uuid = context.get('project_uuid')
            target_lang = self._get_project_target_language(project_uuid)
            field_context = self.get_ticket_field_context(project_uuid)
            lang_instruction = (
                f"Output language requirement: You must write the generated ticket in {target_lang}."
            )
            messages = [
                {
                    "role": "system",
                    "content": f"{AI_UTILS_PROMPTS_MAP['generate_ticket']}\n\n{lang_instruction}"
                },
                {
                    "role": "user",
                    "content": UserContentPrompts.generate_ticket(
                        record_detail, target_lang, field_context
                    )
                }
            ]

            llm_client = get_completion_client_by_model_tier(self.app.data_logger, AI_UTILS_TIER.get('generate_ticket', MODEL_REASONING_TIER.LOW.value))

            response = llm_client.completion(
                purpose=LLMCallPurpose.GENERATE_TICKET,
                messages=messages,
                context=context,
                response_format=gen_completion_format(SCHEMAS_MAP['generate_ticket'])
            )
            if record_token_usage is not None:
                try:
                    usage = BasicLLMAPI._usage_from_response(response)
                    if usage:
                        usage['credit_used'] = llm_client.get_credit_used(usage)
                        record_token_usage(usage)
                except Exception:
                    logger.warning('Failed to record ticket draft token usage', exc_info=True)

            try:
                result = json_repair.loads(response.choices[0].message.content, strict=True)
            except Exception as e:
                logger.exception(f'Failure to parse ticket result: {e}')
                return self._empty_generated_ticket()

            return self._normalize_generated_ticket(result, field_context)

        except Exception as e:
            logger.error(f"Error generating ticket: {str(e)}")
            return self._empty_generated_ticket()

    def gen_kb_record_from_ticket(self, ticket_title, ticket_content, ticket_comments, context):
        """
        Generate a knowledge base record (kb_title, kb_content) from a ticket.
        """
        try:
            context = context or {}
            target_lang = self._get_project_target_language(context.get('project_uuid'))
            lang_instruction = (
                f"Output language requirement: You must write the generated knowledge base record in {target_lang}."
            )
            messages = [
                {
                    'role': 'system',
                    'content': f"{AI_UTILS_PROMPTS_MAP['generate_kb_record_from_ticket']}\n\n{lang_instruction}"
                },
                {
                    'role': 'user',
                    'content': UserContentPrompts.generate_kb_record_from_ticket(ticket_title, ticket_content, ticket_comments, target_lang)
                }
            ]

            llm_client = get_completion_client_by_model_tier(
                self.app.data_logger,
                AI_UTILS_TIER.get('generate_kb_record_from_ticket', MODEL_REASONING_TIER.LOW.value)
            )

            response = llm_client.completion(
                purpose=LLMCallPurpose.GENERATE_KB_RECORD,
                messages=messages,
                context=context,
                response_format=gen_completion_format(SCHEMAS_MAP['generate_kb_record_from_ticket'])
            ).choices[0].message.content

            try:
                result = json_repair.loads(response, strict=True)
            except Exception as e:
                logger.exception(f'Failure to parse kb record result: {e}')
                return '', ''

            kb_title = result.get('kb_title', '')
            kb_content = result.get('kb_content', '')
            return kb_title, kb_content

        except Exception as e:
            logger.error(f"Error generating knowledge base record: {str(e)}")
            return '', ''

    def generate_chat_title(self, query, ai_reply, context):
        try:
            context = context or {}
            project_uuid = context.get('project_uuid')
            target_lang = self._get_project_target_language(project_uuid)
            lang_instruction = (
                f"Output language requirement: You must write the chat title in {target_lang}."
            )
            messages = [
                {
                    "role": "system",
                    "content": f"{AI_UTILS_PROMPTS_MAP['generate_chat_title']}\n\n{lang_instruction}"
                },
                {
                    "role": "user",
                    "content": UserContentPrompts.generate_chat_title(query, ai_reply, target_lang)
                }
            ]

            llm_client = get_completion_client_by_model_tier(
                self.app.data_logger,
                AI_UTILS_TIER.get('generate_chat_title', MODEL_REASONING_TIER.LOW.value)
            )

            response = llm_client.completion(
                purpose=LLMCallPurpose.GENERATE_CHAT_TITLE,
                messages=messages,
                context=context,
                response_format=gen_completion_format(SCHEMAS_MAP['generate_chat_title'])
            ).choices[0].message.content

            try:
                result = json_repair.loads(response, strict=True)
            except Exception as e:
                logger.exception(f'Failure to parse chat title result: {e}')
                return ''

            return (result.get('title') or '').strip()
        except Exception as e:
            logger.error(f"Error generating chat title: {e}")
            return ''

    def generate_summary(self, connection_type, project_uuid,  content, context):
        try:
            system_prompts = GENERATE_SUMMARY_PROMPTS_MAP.get(connection_type, GENERATE_SUMMARY_PROMPTS_MAP['documents'])
            target_lang = self._get_project_target_language(project_uuid)
            lang_instruction = (
                f"Output language requirement: You must write the summary in {target_lang}. "
            )
            messages = [
                {
                    "role": "system",
                    "content": f"{system_prompts}\n\n{lang_instruction}"
                },
                {
                    "role": "user",
                    "content": f"""{content}"""
                }
            ]
            
            llm_client = get_completion_client_by_model_tier(self.app.data_logger, AI_UTILS_TIER.get('generate_summary', MODEL_REASONING_TIER.LOW.value))

            response = llm_client.completion(
                purpose=LLMCallPurpose.GENERATE_SUMMARY,
                log_fields={'connection_type': connection_type},
                messages=messages,
                context=context or {},
            )
            return response.choices[0].message.content.strip()
        except Exception as e:
            logger.error(f"Error generating summary: {e}")
            raise

    def rank_records_by_relevance(self, query_record, candidate_records, context, tool_name=None):
        try:
            if not candidate_records:
                return [], {
                    'input_tokens': 0,
                    'output_tokens': 0,
                    'total_tokens': 0,
                    'cached_tokens': 0
                }
            if isinstance(query_record, dict):
                query_record = f"""Title: {query_record.get('title', 'N/A')}
Summary: {query_record.get('ai_summary', 'N/A')}"""

            candidates_text = []
            candidate_keys = []
            for candidate in candidate_records:
                if '_id' in candidate:
                    record_id = candidate['_id']
                elif 'pk' in candidate:
                    record_id = candidate['pk']
                else:
                    continue
                try:
                    record_id = int(record_id)
                except:
                    pass
                if ExtraSourceType.is_valid(candidate.get('type')):
                    connection_id = candidate.get('type')
                else:
                    connection_id = candidate.get('connection_id', 'unknown')
                try:
                    connection_id = int(connection_id)
                except:
                    pass
                new_candidate = {
                    'connection_id': connection_id,
                    'record_id': record_id
                }
                candidate_keys.append(copy(new_candidate))
                title = candidate.get('title')
                if title:
                    new_candidate['title'] = title
                summary = candidate.get('ai_summary')
                if summary:
                    new_candidate['summary'] = summary
                snippets = candidate.get('snippets')
                if snippets:
                    new_candidate['snippets'] = snippets
                candidates_text.append(new_candidate)
            
            candidates_text = convert_to_json_code_block(candidates_text)

            messages = [
                {
                    "role": "system",
                    "content": AI_UTILS_PROMPTS_MAP['rank_relevant_records']
                },
                {
                    "role": "user",
                    "content": UserContentPrompts.rank_relevant_records(query_record, candidates_text)
                }
            ]

            llm_client = get_completion_client_by_model_tier(self.app.data_logger, AI_UTILS_TIER.get('rerank_relevance', MODEL_REASONING_TIER.MEDIUM.value))

            response = llm_client.completion(
                purpose=LLMCallPurpose.RERANK,
                log_fields={'tool': tool_name, 'candidates': len(candidate_keys)},
                messages=messages,
                context=context,
                response_format=gen_completion_format(SCHEMAS_MAP['rank_relevant_records'], 'rank_relevant_records')
            )

            token_usage = {
                'input_tokens': response.usage.prompt_tokens,
                'output_tokens': response.usage.completion_tokens,
                'total_tokens': response.usage.total_tokens,
                'cached_tokens': BasicLLMAPI._extract_cached_tokens_from_usage(response.usage)
            }
            token_usage['credit_used'] = llm_client.get_credit_used(token_usage)
            token_usage['uncached_credit_used'] = llm_client.get_uncached_credit_used(token_usage)

            response = response.choices[0].message.content

            try:
                results = json_repair.loads(response, strict=True).get('results', [])
            except Exception as e:
                logger.exception(f'Failure to rerank relevance: {e}')
                return [], token_usage

            validated_keys = []
            for result in results:
                try:
                    connection_id = int(result.get('connection_id'))
                except:
                    connection_id = result.get('connection_id', 'unknown')
                try:
                    record_id = int(result.get('record_id'))
                except:
                    record_id = result.get('record_id')
                # sometime ai response a dict not a str
                if {'connection_id': connection_id, 'record_id': record_id} in candidate_keys and \
                    f'{record_id}:{connection_id}' not in validated_keys:
                    validated_keys.append(f'{record_id}:{connection_id}')
            return validated_keys, token_usage

        except Exception as e:
            logger.error(f"Error ranking related records: {e}")
            raise

    def _rank_search_results(
        self,
        query,
        search_result,
        context,
        limit,
        project_uuid,
        connection_id_type_map,
        call_back=None,
        tool_name=None,
        ordered_candidate_keys=None,
    ):
        """
        search_results: a map of {
            'connection_id': {
                'record_id': record # 'record_id', i.e., _pk in seadb, _id in seaqa-indexer
            }
        }
        """
        if not search_result:
            return [], {
                'input_tokens': 0,
                'output_tokens': 0,
                'total_tokens': 0,
                'cached_tokens': 0
            }

        if ordered_candidate_keys is not None:
            filtered_search_result = {}
            for conn_key, rec_id in ordered_candidate_keys:
                conn_map = search_result.get(conn_key)
                if conn_map and rec_id in conn_map:
                    filtered_search_result.setdefault(conn_key, {})[rec_id] = conn_map[rec_id]
            search_result = filtered_search_result
            if not search_result:
                return [], {
                    'input_tokens': 0,
                    'output_tokens': 0,
                    'total_tokens': 0,
                    'cached_tokens': 0
                }

        # get rerank required data (title, ai_summary)
        time_begin = time.time()
        search_result = get_title_and_ai_summary_of_search_results(
            search_result, self.app.seadb_service, project_uuid, connection_id_type_map,
        )
        time_end = time.time()
        if isinstance(call_back, ChatCallBacker):
            call_back('update_execution_detail', {'Request title and ai_summary': f'time usage: {round(time_end - time_begin, 2)} s'})

        if not search_result:
            return [], {
                'input_tokens': 0,
                'output_tokens': 0,
                'total_tokens': 0,
                'cached_tokens': 0
            }

        new_records = []
        candidate_pairs = []
        if ordered_candidate_keys is not None:
            seen_ordered = set()
            for conn_key, rec_id in ordered_candidate_keys:
                key = (conn_key, rec_id)
                if key in seen_ordered:
                    continue
                conn_map = search_result.get(conn_key)
                if conn_map and rec_id in conn_map:
                    seen_ordered.add(key)
                    candidate_pairs.append(key)
                    new_records.append(conn_map[rec_id])
        else:
            for conn_key, record_id_record_map in search_result.items():
                for rec_id, record in record_id_record_map.items():
                    candidate_pairs.append((conn_key, rec_id))
                    new_records.append(record)

        search_result_after_ranked = {}
        ordered_pairs = []

        # Skip LLM rerank when mixed recall is already small enough to return as-is.
        if len(new_records) <= 5:
            rerank_token_usage = {
                'input_tokens': 0,
                'output_tokens': 0,
                'total_tokens': 0,
                'cached_tokens': 0
            }
            for connection_id, record_id in candidate_pairs[:limit]:
                ordered_pairs.append((connection_id, record_id))
                search_result_after_ranked.setdefault(connection_id, {})[record_id] = search_result[connection_id][record_id]
            if isinstance(call_back, ChatCallBacker):
                call_back('update_execution_detail', {
                    'Rerank search records': f'skipped: mixed results {len(new_records)} <= 5',
                })
        else:
            # rank relevance
            time_begin = time.time()
            ranked_record_id_connection_pairs, rerank_token_usage = self.rank_records_by_relevance(query, new_records, context, tool_name=tool_name)
            ranked_record_id_connection_pairs = ranked_record_id_connection_pairs[:limit]
            seen_pairs = set()
            for pair in ranked_record_id_connection_pairs:
                after_unpack = pair.split(':')
                if len(after_unpack) != 2:
                    continue
                record_id, connection_id = after_unpack
                try:
                    connection_id = int(connection_id)
                except:
                    connection_id = connection_id
                try:
                    record_id = int(record_id)
                except:
                    logger.warning(f'Invalid record_id: {record_id}')
                
                conn_results = search_result.get(connection_id)
                if conn_results and record_id in conn_results:
                    key = (connection_id, record_id)
                    if key not in seen_pairs:
                        seen_pairs.add(key)
                        ordered_pairs.append(key)
                        search_result_after_ranked.setdefault(connection_id, {})[record_id] = conn_results[record_id]

            time_end = time.time()
            if isinstance(call_back, ChatCallBacker):
                call_back('update_execution_detail', {'Rerank search records': f'time usage: {round(time_end - time_begin, 2)} s; tokens usage: {rerank_token_usage["total_tokens"]} (↑{rerank_token_usage["input_tokens"]} ↓{rerank_token_usage["output_tokens"]})'})

        if not search_result_after_ranked:
            return [], rerank_token_usage
        
        # Get lightweight metadata only; record content is read separately.
        time_begin = time.time()
        search_result_after_ranked = get_search_result_metadata(
            search_result_after_ranked, self.app.seadb_service, project_uuid, connection_id_type_map,
        )
        time_end = time.time()
        if isinstance(call_back, ChatCallBacker):
            call_back('update_execution_detail', {'Request search metadata': f'time usage: {round(time_end - time_begin, 2)} s'})

        # Restore global reranked order across connections instead of grouping by connection_id.
        ranked_records = []
        for conn_key, rec_id in ordered_pairs:
            conn_map = search_result_after_ranked.get(conn_key)
            if not conn_map or rec_id not in conn_map:
                continue
            rec = conn_map[rec_id]
            source_type = rec.get('type') or connection_id_type_map.get(conn_key, '')
            if source_type and not rec.get('type'):
                rec['type'] = source_type
            if 'connection_id' not in rec and not ExtraSourceType.is_valid(source_type):
                rec['connection_id'] = conn_key
            if '_id' not in rec:
                rec['_id'] = rec_id
            ranked_records.append(rec)

        return ranked_records, rerank_token_usage
    
    def search(self, query, connections, extra_sources, context, limit=100, call_back=None, tool_name=None):
        if limit <= 0:
            return [], ''

        connection_ids = []
        connection_id_type_map = {}

        for conn in connections:
            conn_id = conn['id']
            connection_ids.append(conn_id)
            connection_id_type_map[conn_id] = conn['type']

        connection_ids = ','.join([str(connection_id) for connection_id in connection_ids])

        connection_id_type_map.update({
            ExtraSourceType.KNOWLEDGE_BASE.value: ExtraSourceType.KNOWLEDGE_BASE.value,
            ExtraSourceType.TICKET.value: ExtraSourceType.TICKET.value,
            ExtraSourceType.PORTAL_ISSUE.value: ExtraSourceType.PORTAL_ISSUE.value,
        })

        skip_search_record_hashes = context.get('skip_search_record_hashes', [])

        # keywords search data
        time_begin = time.time()
        project_uuid = context['project_uuid']
        records = self.app.seaqa_indexer_api.keyword_search(query, project_uuid, connection_ids, extra_sources)
        search_results = search_records_to_map(records, {}, skip_search_record_hashes)
        time_end = time.time()
        if isinstance(call_back, ChatCallBacker):
            call_back('update_execution_detail', {'Keywords search': f'time usage: {round(time_end - time_begin, 2)} s'})

        # semantic search data
        time_begin = time.time()
        query_vector = self.app.embedding_api.generate(
            query, context,
            purpose=LLMCallPurpose.SEARCH_QUERY_EMBEDDING, log_fields={'tool': tool_name},
        )
        records = self.app.seaqa_indexer_api.vector_search(query_vector, project_uuid, connection_ids, extra_sources)
        search_results = search_records_to_map(records, search_results, skip_search_record_hashes)
        time_end = time.time()
        if isinstance(call_back, ChatCallBacker):
            call_back('update_execution_detail', {'Vector search': f'time usage: {round(time_end - time_begin, 2)} s'})

        # rerank search data (already in global reranked order)
        ranked_records, rerank_token_usage = self._rank_search_results(
            query, search_results, context, limit, uuid_str_to_32_chars(project_uuid),
            connection_id_type_map, call_back, tool_name=tool_name,
        )

        return ranked_records, rerank_token_usage

    @staticmethod
    def _normalize_stage_records(stage_records):
        """Deduplicate a single retrieval stage's hits while preserving 1-based original rank."""
        out = []
        seen = set()
        for item in stage_records or []:
            if not isinstance(item, dict):
                continue
            st = item.get('type', '')
            is_extra = ExtraSourceType.is_valid(st)
            raw_cid = item.get('connection_id')
            try:
                cid = None if is_extra else int(raw_cid)
            except (TypeError, ValueError):
                cid = None if is_extra else raw_cid
            raw_rid = item.get('_id')
            try:
                rid = int(raw_rid)
            except (TypeError, ValueError):
                rid = raw_rid
            key = (st, cid, rid)
            if key in seen:
                continue
            seen.add(key)
            score_val = item.get('score')
            try:
                score_val = float(score_val) if score_val is not None else None
            except (TypeError, ValueError):
                score_val = None
            out.append({
                'source_type': st,
                'connection_id': cid,
                'record_id': rid,
                'rank': len(out) + 1,
                'score': score_val,
                'title': item.get('title', ''),
            })
        return out

    @staticmethod
    def _fuse_stage_records(keyword_records, vector_records, fusion_mode='none', rrf_k=60, rerank_input_limit=None):
        """Fuse deduplicated keyword & vector stage lists under none / round_robin / rrf."""
        kw_by_key = {(r['source_type'], r['connection_id'], r['record_id']): r for r in keyword_records}
        vec_by_key = {(r['source_type'], r['connection_id'], r['record_id']): r for r in vector_records}

        def _entry(key, fusion_score=None):
            kr = kw_by_key.get(key)
            vr = vec_by_key.get(key)
            base = kr or vr
            stages = []
            if kr is not None:
                stages.append('keyword')
            if vr is not None:
                stages.append('vector')
            scores = [x['score'] for x in (kr, vr) if x is not None and x.get('score') is not None]
            return {
                'source_type': base['source_type'],
                'connection_id': base['connection_id'],
                'record_id': base['record_id'],
                'title': (kr or {}).get('title') or (vr or {}).get('title') or '',
                'score': max(scores) if scores else None,
                'fusion_score': round(fusion_score, 8) if fusion_score is not None else None,
                'keyword_rank': kr['rank'] if kr else None,
                'vector_rank': vr['rank'] if vr else None,
                'stages': stages,
            }

        ordered_entries = []
        if fusion_mode == 'rrf':
            all_keys = list(dict.fromkeys(list(kw_by_key.keys()) + list(vec_by_key.keys())))
            scored = []
            for key in all_keys:
                kr = kw_by_key.get(key)
                vr = vec_by_key.get(key)
                kw_rank = kr['rank'] if kr else None
                vec_rank = vr['rank'] if vr else None
                score = (1.0 / (rrf_k + kw_rank) if kw_rank else 0.0) + (
                    1.0 / (rrf_k + vec_rank) if vec_rank else 0.0
                )
                hits = (1 if kw_rank else 0) + (1 if vec_rank else 0)
                best_rank = min(r for r in (kw_rank, vec_rank) if r is not None)
                scored.append((
                    -score,
                    -hits,
                    best_rank,
                    kw_rank if kw_rank is not None else 10**9,
                    vec_rank if vec_rank is not None else 10**9,
                    key,
                    score,
                ))
            scored.sort(key=lambda t: t[:5])
            ordered_entries = [_entry(t[5], fusion_score=t[6]) for t in scored]
        elif fusion_mode == 'round_robin':
            seen = set()
            max_len = max(len(keyword_records), len(vector_records))
            for i in range(max_len):
                for stage_list in (keyword_records, vector_records):
                    if i < len(stage_list):
                        r = stage_list[i]
                        key = (r['source_type'], r['connection_id'], r['record_id'])
                        if key not in seen:
                            seen.add(key)
                            ordered_entries.append(_entry(key))
        else:
            seen = set()
            for r in list(keyword_records) + list(vector_records):
                key = (r['source_type'], r['connection_id'], r['record_id'])
                if key not in seen:
                    seen.add(key)
                    ordered_entries.append(_entry(key))

        if rerank_input_limit is not None and rerank_input_limit > 0:
            ordered_entries = ordered_entries[:rerank_input_limit]
        return ordered_entries

    def search_with_trace(
        self,
        query,
        connections,
        extra_sources,
        context,
        limit=5,
        tool_name='eval_search',
        keyword_count=25,
        vector_count=25,
        score_threshold=None,
        fusion_mode='none',
        rrf_k=60,
        rerank_input_limit=None,
        skip_rerank=False,
    ):
        """Run the hybrid search + optional fusion + LLM rerank pipeline, returning stage traces."""
        token_fields = ('input_tokens', 'output_tokens', 'cached_tokens', 'total_tokens')
        search_params = {
            'keyword_count': keyword_count,
            'vector_count': vector_count,
            'score_threshold': score_threshold if score_threshold is not None else 0.5,
            'fusion_mode': fusion_mode,
            'rrf_k': rrf_k,
            'rerank_input_limit': rerank_input_limit,
            'skip_rerank': bool(skip_rerank),
            'limit': limit,
        }
        if limit <= 0:
            return {
                'keyword_records': [],
                'vector_records': [],
                'raw_recalled_records': [],
                'fused_records': [],
                'reranked_records': [],
                'search_params': search_params,
                'embedding_token_usage': dict.fromkeys(token_fields, 0),
                'rerank_token_usage': dict.fromkeys(token_fields, 0),
                'token_usage': dict.fromkeys(token_fields, 0),
                'timings_ms': {'keyword_search': 0, 'vector_search': 0, 'rerank': 0, 'total': 0},
            }

        total_begin = time.monotonic()
        connection_ids = []
        connection_id_type_map = {}
        for conn in connections:
            conn_id = conn['id']
            connection_ids.append(conn_id)
            connection_id_type_map[conn_id] = conn['type']
        connection_ids_str = ','.join(str(cid) for cid in connection_ids)
        connection_id_type_map.update({
            ExtraSourceType.KNOWLEDGE_BASE.value: ExtraSourceType.KNOWLEDGE_BASE.value,
            ExtraSourceType.TICKET.value: ExtraSourceType.TICKET.value,
            ExtraSourceType.PORTAL_ISSUE.value: ExtraSourceType.PORTAL_ISSUE.value,
        })

        skip_search_record_hashes = context.get('skip_search_record_hashes', [])
        project_uuid = context['project_uuid']

        t0 = time.monotonic()
        kw_records = (
            self.app.seaqa_indexer_api.keyword_search(
                query, project_uuid, connection_ids_str, extra_sources, count=keyword_count,
            )
            if keyword_count > 0
            else []
        )
        search_results = search_records_to_map(kw_records, {}, skip_search_record_hashes)
        kw_ms = int((time.monotonic() - t0) * 1000)

        t1 = time.monotonic()
        embedding_usage = dict.fromkeys(token_fields, 0)
        if vector_count > 0:
            query_vector, embedding_usage = self.app.embedding_api.generate_with_usage(
                query, context,
                purpose=LLMCallPurpose.SEARCH_QUERY_EMBEDDING, log_fields={'tool': tool_name},
            )
            vec_records = self.app.seaqa_indexer_api.vector_search(
                query_vector,
                project_uuid,
                connection_ids_str,
                extra_sources,
                count=vector_count,
                score_threshold=score_threshold,
            )
        else:
            vec_records = []
        search_results = search_records_to_map(vec_records, search_results, skip_search_record_hashes)
        vec_ms = int((time.monotonic() - t1) * 1000)

        keyword_trace = self._normalize_stage_records(kw_records)
        vector_trace = self._normalize_stage_records(vec_records)
        fused_records = self._fuse_stage_records(
            keyword_trace,
            vector_trace,
            fusion_mode=fusion_mode,
            rrf_k=rrf_k,
            rerank_input_limit=rerank_input_limit,
        )

        raw_meta_by_key = {}
        for stage_name, stage_records in (('keyword', kw_records), ('vector', vec_records)):
            for item in stage_records or []:
                if not isinstance(item, dict):
                    continue
                st = item.get('type', '')
                is_extra = ExtraSourceType.is_valid(st)
                raw_cid = item.get('connection_id')
                try:
                    cid = None if is_extra else int(raw_cid)
                except (TypeError, ValueError):
                    cid = None if is_extra else raw_cid
                raw_rid = item.get('_id')
                try:
                    rid = int(raw_rid)
                except (TypeError, ValueError):
                    rid = raw_rid
                key = (st, cid, rid)
                meta = raw_meta_by_key.setdefault(key, {'score': None, 'title': '', 'stages': []})
                if stage_name not in meta['stages']:
                    meta['stages'].append(stage_name)
                if item.get('title') and not meta['title']:
                    meta['title'] = item['title']
                raw_score = item.get('score')
                if raw_score is not None:
                    try:
                        sc = float(raw_score)
                        if meta['score'] is None or sc > meta['score']:
                            meta['score'] = sc
                    except (TypeError, ValueError):
                        pass

        raw_recalled_records = []
        for conn_key, rec_map in search_results.items():
            for rec_id, rec in rec_map.items():
                source_type = rec.get('type') or connection_id_type_map.get(conn_key, '')
                is_extra = ExtraSourceType.is_valid(source_type)
                resolved_cid = None if is_extra else rec.get('connection_id', conn_key)
                resolved_rid = rec.get('_id', rec_id)
                meta = raw_meta_by_key.get((source_type, resolved_cid, resolved_rid)) or {}
                raw_recalled_records.append({
                    'source_type': source_type,
                    'connection_id': resolved_cid,
                    'record_id': resolved_rid,
                    'score': meta.get('score'),
                    'title': meta.get('title') or rec.get('title', ''),
                    'stages': meta.get('stages') or [],
                })
        raw_recalled_records.sort(key=lambda r: float(r.get('score') or 0), reverse=True)

        if skip_rerank:
            rerank_ms = 0
            rerank_token_usage = dict.fromkeys(token_fields, 0)
            reranked_records = [
                {
                    'source_type': r['source_type'],
                    'connection_id': r['connection_id'],
                    'record_id': r['record_id'],
                    'title': r.get('title', ''),
                    'ai_summary': '',
                }
                for r in fused_records[:limit]
            ]
        else:
            use_ordered_keys = (fusion_mode != 'none') or (rerank_input_limit is not None)
            ordered_candidate_keys = None
            if use_ordered_keys:
                ordered_candidate_keys = [
                    (
                        r['source_type'] if ExtraSourceType.is_valid(r['source_type']) else r['connection_id'],
                        r['record_id'],
                    )
                    for r in fused_records
                ]
            t2 = time.monotonic()
            ranked_list, rerank_token_usage = self._rank_search_results(
                query,
                search_results,
                context,
                limit,
                uuid_str_to_32_chars(project_uuid),
                connection_id_type_map,
                call_back=None,
                tool_name=tool_name,
                ordered_candidate_keys=ordered_candidate_keys,
            )
            rerank_ms = int((time.monotonic() - t2) * 1000)

            reranked_records = []
            for rec in ranked_list:
                source_type = rec.get('type', '')
                is_extra = ExtraSourceType.is_valid(source_type)
                reranked_records.append({
                    'source_type': source_type,
                    'connection_id': None if is_extra else rec.get('connection_id'),
                    'record_id': rec.get('_id'),
                    'title': rec.get('title', ''),
                    'ai_summary': rec.get('ai_summary', ''),
                })

        rerank_model = None
        if not skip_rerank:
            try:
                rerank_client = get_completion_client_by_model_tier(
                    self.app.data_logger,
                    AI_UTILS_TIER.get('rerank_relevance', MODEL_REASONING_TIER.MEDIUM.value),
                )
                rerank_model = getattr(rerank_client, 'model', None)
            except Exception:
                rerank_model = None
        embedding_model = getattr(self.app.embedding_api, 'model', None)

        return {
            'keyword_records': keyword_trace,
            'vector_records': vector_trace,
            'raw_recalled_records': raw_recalled_records,
            'fused_records': fused_records,
            'reranked_records': reranked_records,
            'search_params': search_params,
            'embedding_model': embedding_model,
            'rerank_model': rerank_model,
            'embedding_token_usage': embedding_usage or None,
            'rerank_token_usage': rerank_token_usage,
            'token_usage': {
                key: embedding_usage[key] + rerank_token_usage[key] for key in token_fields
            } if embedding_usage else None,
            'timings_ms': {
                'keyword_search': kw_ms,
                'vector_search': vec_ms,
                'rerank': rerank_ms,
                'total': int((time.monotonic() - total_begin) * 1000),
            },
        }
