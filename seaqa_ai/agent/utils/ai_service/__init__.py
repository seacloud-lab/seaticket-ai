import logging

from seaqa_ai.utils.constants import AIScenario, MODEL_REASONING_TIER
from seaqa_ai.utils.llm_api import get_decision_client

from .decision_services.agent_rebuild_analysis_check import completion

logger = logging.getLogger(__name__)


class AgentAIService:
    def __init__(self, data_logger):
        self.data_logger = data_logger

    def needs_reanalysis(
        self,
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
            {'tool_name': item.get('tool_name'), 'status': item.get('status')}
            for item in (current_suggestions or [])
            if isinstance(item, dict)
        ]
        payload = {
            'user_instruction': instruction,
            'existing_analysis': analysis_summary,
            'current_suggestions': suggestions_summary,
        }
        usage_context = {
            'scenario': AIScenario.AGENT.value,
            'project_uuid': context.get('project_uuid'),
            'run_id': context.get('run_id'),
        }

        try:
            backend, client = get_decision_client(self.data_logger, MODEL_REASONING_TIER.LOW.value)
            if backend == 'completion':
                return completion.evaluate(client, payload, usage_context)
            raise ValueError(f'Unsupported decision backend: {backend!r}')
        except Exception:
            logger.warning(
                'Failed to check whether regeneration needs reanalysis; defaulting to True.',
                exc_info=True,
            )
            return True
