import logging
import jwt
import json
from flask import Flask, request, Response, stream_with_context
from seaqa_ai import config
from seaqa_ai.utils import chunk_text, gen_record_hash, uuid_str_to_32_chars
from seaqa_ai.utils.constants import AIScenario, ConnectionType, ExtraSourceType, LLMCallPurpose
from seaqa_ai.db.models import ProjectConnection
from seaqa_ai.skills.loader import (
    load_builtin_skill_summaries_map,
    load_builtin_skill,
    load_builtin_skill_content,
    serialize_skill_summary,
    serialize_skill_spec,
)
from seaqa_ai.utils import chunk_text
from seaqa_ai.utils.constants import AIScenario, LLMCallPurpose
from seaqa_ai.services.chat_service import SyncChat, StreamingChat
from seaqa_ai.agent.agent_service import MissingRequiredLinkedTicket
from seaqa_ai.agent.agent_service.run_rebuilder import regenerate_agent_suggestions as regenerate

logger = logging.getLogger(__name__)
flask_app = Flask(__name__)

def check_auth_token(req):
    auth = req.headers.get('Authorization', '').split()
    if not auth or auth[0].lower() != 'token' or len(auth) != 2:
        return False

    token = auth[1]
    if not token:
        return False

    private_key = config.JWT_PRIVATE_KEY
    try:
        jwt.decode(token, private_key, algorithms=['HS256'])
    except (jwt.ExpiredSignatureError, jwt.InvalidSignatureError) as e:
        return False

    return True


@flask_app.route('/internal/skills/builtins', methods=['GET'])
def list_builtin_skills_api():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        skills = [
            serialize_skill_summary(skill)
            for skill in load_builtin_skill_summaries_map().values()
        ]
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

    return {'skills': skills}, 200


@flask_app.route('/internal/skills/builtins/<skill_name>', methods=['GET'])
def get_builtin_skill_api(skill_name):
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        skill = load_builtin_skill(skill_name)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

    if not skill:
        return {'error_msg': 'Skill not found.'}, 404
    content = load_builtin_skill_content(skill_name)
    return {'skill': serialize_skill_spec(skill, content)}, 200


# completion API
@flask_app.route('/get-ai-reply', methods=['POST'])
def get_ai_reply():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    message = data.get('query')
    attachments = data.get('attachments', [])
    session_uuid = data.get('session_uuid')
    project_uuid = data.get('project_uuid')
    org_id = data.get('org_id')
    llm_model = data.get('llm_model')
    stream = data.get('stream', False)
    project_prompt = data.get('project_prompt', '')
    is_external_portal = data.get('is_external_portal', False) is True
    portal_chat_prompt = data.get('portal_chat_prompt', '')
    connection_ids = data.get('connection_ids')
    extra_sources = data.get('extra_sources')
    disabled_builtin_skills = data.get('disabled_builtin_skills') or []
    history_messages = data.get('history_messages')
    scenario = data.get('scenario', AIScenario.CHAT.value)
    context = {
        'session_uuid': session_uuid,
        'project_uuid': project_uuid,
        'org_id': org_id,
        'project_prompt': project_prompt,
        'is_external_portal': is_external_portal,
        'portal_chat_prompt': portal_chat_prompt,
        'connection_ids': connection_ids,
        'extra_sources': extra_sources,
        'disabled_builtin_skills': disabled_builtin_skills if isinstance(disabled_builtin_skills, list) else [],
        'history_messages': history_messages if isinstance(history_messages, list) else None,
        'skip_search_record_hashes': [
            gen_record_hash(attachment.get('type'), attachment.get('connection_id'), attachment.get('record_id'))
            for attachment in attachments
            if isinstance(attachment, dict) and attachment.get('record_id') is not None
        ],
        'scenario': scenario,
    }
    if not is_external_portal:
        username = data.get('username')
        if not username:
            return {'error_msg': 'username invalid.'}, 400
        context['username'] = username

    if not message:
        return {'error_msg': 'question invalid.'}, 400
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400
    if not isinstance(attachments, list):
        return {'error_msg': 'attachments invalid.'}, 400
    if scenario == AIScenario.EVALUATION.value and llm_model and llm_model not in config.LLM_MODEL_ID_MODELS_MAP:
        return {'error_msg': 'Unknown llm_model.'}, 400
    
    if stream:
        chat_service = StreamingChat(flask_app.app)
        return Response(
            stream_with_context(chat_service(message, attachments, context, llm_model)),
                content_type='text/event-stream',
                headers={
                    'Cache-Control': 'no-cache',
                    'X-Accel-Buffering': 'no'
                }
            )
    else:
        chat_service = SyncChat(flask_app.app)
        try:
            return chat_service(message, attachments, context, llm_model), 200
        except Exception as e:
            logger.exception(e)
            return {'error_msg': 'Internet server error.'}, 500

# AI utils
@flask_app.route('/validate-chat-input', methods=['POST'])
def validate_chat_input():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    query = data.get('query')
    attachments = data.get('attachments', [])
    if not isinstance(query, str) or not query.strip():
        return {'error_msg': 'query invalid.'}, 400
    if not isinstance(attachments, list):
        return {'error_msg': 'attachments invalid.'}, 400

    context = {
        'org_id': data.get('org_id'),
        'project_uuid': data.get('project_uuid'),
        'session_uuid': data.get('session_uuid'),
        'project_prompt': data.get('project_prompt', ''),
        'is_external_portal': data.get('is_external_portal', False) is True,
        'portal_chat_prompt': data.get('portal_chat_prompt', ''),
        'scenario': data.get('scenario', AIScenario.CHAT.value),
    }
    try:
        result = flask_app.app.ai_services.validate_chat_input(query, attachments, context)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500
    return result, 200


@flask_app.route('/generate-chat-title', methods=['POST'])
def generate_chat_title():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    query = data.get('query')
    ai_reply = data.get('ai_reply')
    org_id = data.get('org_id')
    project_uuid = data.get('project_uuid')
    session_uuid = data.get('session_uuid')
    scenario = data.get('scenario', AIScenario.CHAT.value)

    if not query:
        return {'error_msg': 'query invalid.'}, 400
    if not ai_reply:
        return {'error_msg': 'ai_reply invalid.'}, 400
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400

    context = {
        'org_id': org_id,
        'project_uuid': project_uuid,
        'session_uuid': session_uuid,
        'scenario': scenario,
    }

    try:
        title = flask_app.app.ai_services.generate_chat_title(query, ai_reply, context)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500
    return {'title': title}, 200


@flask_app.route('/convert-record-to-ticket', methods=['POST'])
def convert_record_to_ticket():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    record_detail = data.get('record_detail')
    org_id = data.get('org_id')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.RECORD_GENERATION.value)

    context = {
        'org_id': org_id,
        'project_uuid': project_uuid,
        'scenario': scenario,
    }

    if not record_detail:
        return {'error_msg': 'record_detail invalid.'}, 400

    try:
        draft = flask_app.app.ai_services.gen_ticket_from_record(record_detail, context) or {}
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500
    tags = draft.get('tags') if isinstance(draft.get('tags'), list) else []
    priority = draft.get('priority')
    if isinstance(priority, bool) or not isinstance(priority, int):
        priority = 0
    return {
        'title': draft.get('title', ''),
        'description': draft.get('description', ''),
        'type': draft.get('type', '') or '',
        'priority': priority,
        'tags': tags,
    }, 200


@flask_app.route('/convert-ticket-to-kb-record', methods=['POST'])
def convert_ticket_to_kb_record():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    ticket_title = data.get('ticket_title')
    ticket_content = data.get('ticket_content')
    ticket_comments = data.get('ticket_comments') or data.get('comments') or []

    org_id = data.get('org_id')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.RECORD_GENERATION.value)

    context = {
        'org_id': org_id,
        'project_uuid': project_uuid,
        'scenario': scenario,
    }

    if not ticket_title and not ticket_content:
        return {'error_msg': 'ticket data invalid.'}, 400
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400
    if ticket_comments and not isinstance(ticket_comments, list):
        return {'error_msg': 'ticket_comments invalid.'}, 400

    try:
        kb_title, kb_content = flask_app.app.ai_services.gen_kb_record_from_ticket(ticket_title or '', ticket_content or '', ticket_comments or [], context)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

    return {'kb_title': kb_title, 'kb_content': kb_content}, 200

@flask_app.route('/generate-summary', methods=['POST'])
def generate_summary():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied.'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        return {'error_msg': 'Bad request.'}, 400

    connection_type = data.get('type')
    content = data.get('content')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.SUMMARY.value)

    if not connection_type:
        return {'error_msg': 'type invalid.'}, 400
    if not content:
        return {'error_msg': 'content invalid'}, 400
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400

    context = {
        'project_uuid': project_uuid,
        'scenario': scenario,
    }
    try:
        summary = flask_app.app.ai_services.generate_summary(connection_type, project_uuid, content, context)
        result = {"summary": summary}
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500
    return result, 200


@flask_app.route('/rank-related-records', methods=['POST'])
def rank_records_by_relevance():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied.'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        return {'error_msg': 'Bad request.'}, 400

    query_record = data.get('query_record')
    candidate_records = data.get('candidate_records')
    org_id = data.get('org_id')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.SEARCH.value)

    if not query_record:
        return {'error_msg': 'query_record invalid.'}, 400
    if not candidate_records:
        return {'error_msg': 'candidate_records invalid.'}, 400
    if not isinstance(candidate_records, list):
        return {'error_msg': 'candidate_records must be a list.'}, 400
    if not org_id:
        return {'error_msg': 'org_id invalid.'}, 400
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400

    context = {
        'org_id': org_id,
        'project_uuid': project_uuid,
        'scenario': scenario,
    }

    try:
        ranked_ids = flask_app.app.ai_services.rank_records_by_relevance(query_record, candidate_records, context)[0]
        return {'ranked_ids': ranked_ids}, 200
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

# Embedding APIs
@flask_app.route('/embedding/generate', methods=['POST'])
def generate_embedding():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied.'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        return {'error_msg': 'Bad request.'}, 400

    content = data.get('content')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.UNKNOWN.value)

    if not content:
        return {'error_msg': 'content invalid'}, 400 
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400

    context = {
        'project_uuid': project_uuid,
        'scenario': scenario,
    }

    try:
        embedding = flask_app.app.embedding_api.generate(
            content, context, purpose=LLMCallPurpose.TEXT_EMBEDDING,
        )
        return {'embedding': embedding}, 200
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

@flask_app.route('/embedding/generate-by-chunks', methods=['POST'])
def generate_chunks_embedding():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied.'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        return {'error_msg': 'Bad request.'}, 400

    content = data.get('content')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.SUMMARY.value)

    if not content:
        return {'error_msg': 'content invalid'}, 400 
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400

    context = {
        'project_uuid': project_uuid,
        'scenario': scenario,
    }
    try:

        chunks = chunk_text(content)
        embeddings = flask_app.app.embedding_api.batch_generate(
            chunks, context, purpose=LLMCallPurpose.CHUNK_EMBEDDING,
        )
        if embeddings and len(embeddings) > 0:
            return {'chunks': chunks, 'embeddings': embeddings}, 200
        return {'error_msg': 'No embedding generated.'}, 400
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

@flask_app.route('/embedding/batch-generate', methods=['POST'])
def batch_generate_embeddings():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied.'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        return {'error_msg': 'Bad request.'}, 400

    contents = data.get('contents')
    project_uuid = data.get('project_uuid')
    scenario = data.get('scenario', AIScenario.UNKNOWN.value)

    if not contents or not isinstance(contents, list):
        return {'error_msg': 'contents invalid'}, 400 
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400

    context = {
        'project_uuid': project_uuid,
        'scenario': scenario,
    }

    try:
        embeddings = flask_app.app.embedding_api.batch_generate(
            contents, context, purpose=LLMCallPurpose.BATCH_EMBEDDING,
        )
        return {'embeddings': embeddings}, 200
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500


@flask_app.route('/regenerate-agent-suggestions', methods=['POST'])
def regenerate_agent_suggestions():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    project_uuid = data.get('project_uuid')

    run = data.get('run')
    user_instruction = str(data.get('instruction') or '').strip()
    phase_actions = data.get('phase_actions') or []
    previous_drafts = data.get('previous_drafts', [])
    original_suggestions = data.get('original_suggestions', [])
    removed_suggestion_ids = data.get('removed_suggestion_ids', [])

    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400
    if not isinstance(run, dict):
        return {'error_msg': 'run invalid.'}, 400
    if not user_instruction:
        return {'error_msg': 'instruction invalid.'}, 400
    if not isinstance(phase_actions, list):
        return {'error_msg': 'phase_actions invalid.'}, 400
    if not isinstance(previous_drafts, list):
        return {'error_msg': 'previous_drafts invalid.'}, 400
    if not isinstance(original_suggestions, list):
        return {'error_msg': 'original_suggestions invalid.'}, 400
    if not isinstance(removed_suggestion_ids, list):
        return {'error_msg': 'removed_suggestion_ids invalid.'}, 400

    try:
        result = regenerate(
            flask_app.app,
            project_uuid=project_uuid,
            run=run,
            phase_actions=phase_actions,
            user_instruction=user_instruction,
            previous_drafts=previous_drafts,
            original_suggestions=original_suggestions,
            removed_suggestion_ids=removed_suggestion_ids,
        )
    except (ValueError, MissingRequiredLinkedTicket) as e:
        logger.warning('Failed to regenerate agent suggestions: %s', e)
        return {'error_msg': str(e) or 'Bad request.'}, 400
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500

    return result, 200


@flask_app.route('/internal/analyze/knowledge-gaps', methods=['POST'])
def analyze_knowledge_gaps():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data or b'{}')
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    project_uuid = data.get('project_uuid')
    if not project_uuid or not isinstance(project_uuid, str):
        return {'error_msg': 'project_uuid invalid.'}, 400

    result = flask_app.app.analysis_service.run_knowledge_gaps(project_uuid)
    if result is None:
        return {'error_msg': 'Analysis queue is full.'}, 429
    if result.get('stopped'):
        return {'error_msg': 'Analysis service is stopping.'}, 503

    return result, 200


@flask_app.route('/internal/eval/search', methods=['POST'])
def eval_search_api():
    is_valid = check_auth_token(request)
    if not is_valid:
        return {'error_msg': 'Permission denied'}, 403

    try:
        data = json.loads(request.data)
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Bad request.'}, 400

    query = str(data.get('query') or '').strip()
    project_uuid = str(data.get('project_uuid') or '').strip()
    search_scope = str(data.get('search_scope') or 'all').strip().lower()
    connection_ids = data.get('connection_ids')
    extra_sources = data.get('extra_sources')
    org_id = data.get('org_id')
    scenario = data.get('scenario', AIScenario.EVALUATION.value)
    try:
        limit = int(data.get('limit', 5))
    except (TypeError, ValueError):
        limit = 5

    try:
        keyword_count = int(data.get('keyword_count', 25))
    except (TypeError, ValueError):
        return {'error_msg': 'keyword_count invalid.'}, 400
    try:
        vector_count = int(data.get('vector_count', 25))
    except (TypeError, ValueError):
        return {'error_msg': 'vector_count invalid.'}, 400
    if keyword_count < 0 or vector_count < 0:
        return {'error_msg': 'keyword_count and vector_count must be >= 0.'}, 400

    raw_threshold = data.get('score_threshold')
    score_threshold = None
    if raw_threshold is not None:
        try:
            score_threshold = float(raw_threshold)
        except (TypeError, ValueError):
            return {'error_msg': 'score_threshold invalid.'}, 400

    fusion_mode = str(data.get('fusion_mode') or 'none').strip().lower()
    if fusion_mode not in ('none', 'round_robin', 'rrf'):
        return {'error_msg': 'fusion_mode invalid.'}, 400

    try:
        rrf_k = int(data.get('rrf_k', 60))
    except (TypeError, ValueError):
        return {'error_msg': 'rrf_k invalid.'}, 400
    if rrf_k <= 0:
        return {'error_msg': 'rrf_k must be > 0.'}, 400

    raw_rerank_limit = data.get('rerank_input_limit')
    rerank_input_limit = None
    if raw_rerank_limit is not None:
        try:
            rerank_input_limit = int(raw_rerank_limit)
        except (TypeError, ValueError):
            return {'error_msg': 'rerank_input_limit invalid.'}, 400
        if rerank_input_limit <= 0:
            return {'error_msg': 'rerank_input_limit must be > 0.'}, 400

    skip_rerank = data.get('skip_rerank', False) is True

    if not query:
        return {'error_msg': 'query invalid.'}, 400
    if not project_uuid:
        return {'error_msg': 'project_uuid invalid.'}, 400
    if search_scope not in ('all', 'documents', 'issues', 'tasks'):
        return {'error_msg': 'search_scope invalid.'}, 400

    project_uuid_32 = uuid_str_to_32_chars(project_uuid)
    if search_scope == 'documents':
        allowed_conn_types = set(ConnectionType.get_document_connection_types())
        default_extra = list(ExtraSourceType.get_document_extra_source_types())
    elif search_scope == 'issues':
        allowed_conn_types = set(ConnectionType.get_issue_connection_types())
        default_extra = list(ExtraSourceType.get_issue_extra_source_types())
    elif search_scope == 'tasks':
        allowed_conn_types = set(ConnectionType.get_task_connection_types())
        default_extra = list(ExtraSourceType.get_task_extra_source_types())
    else:
        allowed_conn_types = set(
            ConnectionType.get_document_connection_types()
            + ConnectionType.get_issue_connection_types()
            + ConnectionType.get_task_connection_types()
        )
        default_extra = list(
            ExtraSourceType.get_document_extra_source_types()
            + ExtraSourceType.get_issue_extra_source_types()
            + ExtraSourceType.get_task_extra_source_types()
        )

    if extra_sources is None:
        resolved_extra_sources = default_extra
    else:
        resolved_extra_sources = [s for s in extra_sources if s in default_extra]

    with flask_app.app.ai_services.db_session_class() as db_session:
        if connection_ids is not None:
            connections = ProjectConnection.get_connections_by_ids(
                db_session, project_uuid_32, connection_ids
            )
            connections = [c for c in connections if c['type'] in allowed_conn_types]
        else:
            connections = ProjectConnection.get_connections_by_project_and_types(
                db_session, project_uuid_32, allowed_conn_types
            )

    context = {
        'project_uuid': project_uuid,
        'org_id': org_id,
        'scenario': scenario,
        'skip_search_record_hashes': [],
    }
    try:
        result = flask_app.app.ai_services.search_with_trace(
            query,
            connections,
            resolved_extra_sources,
            context,
            limit=limit,
            keyword_count=keyword_count,
            vector_count=vector_count,
            score_threshold=score_threshold,
            fusion_mode=fusion_mode,
            rrf_k=rrf_k,
            rerank_input_limit=rerank_input_limit,
            skip_rerank=skip_rerank,
        )
        return result, 200
    except Exception as e:
        logger.exception(e)
        return {'error_msg': 'Internet server error.'}, 500


@flask_app.route('/internal/eval/run-agent', methods=['POST'])
def internal_eval_run_agent():
    """Synchronous Agent execution endpoint for offline evaluation."""
    if not check_auth_token(request):
        return {'error_msg': 'Permission denied.'}, 403
    import uuid
    from datetime import datetime, timezone
    from seaqa_ai.agent.agent_service import AgentService
    from seaqa_ai.agent.models import AgentEvent, AgentTask

    data = request.get_json() or {}
    project_uuid = data.get('project_uuid')
    source_type = data.get('source_type')
    connection_id = data.get('connection_id')
    record_id = data.get('record_id')
    event = data.get('event')
    model_override = data.get('model') or None
    skip_records = data.get('skip_records') or []
    scenario = data.get('scenario') or AIScenario.EVALUATION.value

    if not project_uuid or not source_type or record_id is None or not isinstance(event, dict) or not event.get('type'):
        return {'error_msg': 'project_uuid, source_type, record_id, and event (with type) are required.'}, 400
    if model_override and model_override not in config.LLM_MODEL_ID_MODELS_MAP:
        return {
            'error_msg': f'Unknown model override. Available models: {sorted(config.LLM_MODEL_ID_MODELS_MAP.keys())}'
        }, 400

    project = flask_app.app.seaqa_db.get_project_by_uuid(project_uuid)
    if not project:
        return {'error_msg': 'Project not found.'}, 404

    project = dict(project)
    project_uuid_32 = uuid_str_to_32_chars(project['uuid'])
    conn_type_map = {
        'document_connections': ConnectionType.get_document_connection_types(),
        'issue_connections': ConnectionType.get_issue_connection_types(),
        'task_connections': ConnectionType.get_task_connection_types(),
    }
    with flask_app.app.db_session_class() as db_session:
        for ctx_key, types in conn_type_map.items():
            project[ctx_key] = (
                ProjectConnection.get_connections_by_project_and_types(db_session, project_uuid_32, types)
                if types else []
            )

    now_utc = datetime.now(timezone.utc)
    trigger_event = AgentEvent(
        project_uuid=project['uuid'],
        source_type=str(source_type),
        record_id=int(record_id),
        event=event,
        connection_id=int(connection_id) if connection_id is not None else None,
        modified_time=now_utc,
        received_at=now_utc,
    )
    task = AgentTask(
        schema_version=1,
        task_id=f'eval_{uuid.uuid4().hex[:12]}',
        project_uuid=project['uuid'],
        trigger_event=trigger_event,
        created_at=now_utc,
    )
    try:
        result = AgentService(flask_app.app, project).run(
            task,
            model_override=model_override,
            skip_records=skip_records,
            scenario=scenario,
            trigger_auto_actions=False,
        )
        return result, 200
    except Exception as e:
        logger.exception(e)
        return {'error_msg': str(e)}, 500
