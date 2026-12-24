"""Boolean decision helpers backed by LLM completion (and future /v1/decisions API)."""
from __future__ import annotations

import json
import logging

from seaqa_ai.utils import gen_completion_format, parse_json
from seaqa_ai.utils.constants import MODEL_REASONING_TIER
from seaqa_ai.utils.llm_api import get_completion_client_by_model_tier

logger = logging.getLogger(__name__)

BOOL_DECISION_SCHEMA = {
    'type': 'object',
    'properties': {
        'decision': {
            'type': 'boolean',
            'description': 'The boolean decision result.',
        },
    },
    'required': ['decision'],
    'additionalProperties': False,
}

_BOOL_OUTPUT_INSTRUCTION = (
    'Return ONLY a JSON object matching the schema: '
    '{"decision": true} or {"decision": false}.'
)


def _decide_bool_with_completion(
    data_logger,
    *,
    instruction: str,
    payload_text: str,
    timeout: int,
    tier: str,
    purpose=None,
    context=None,
):
    client = get_completion_client_by_model_tier(data_logger, tier)
    client.timeout = timeout
    system_prompt = f'{instruction.strip()}\n{_BOOL_OUTPUT_INSTRUCTION}'
    response = client.completion(
        messages=[
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': payload_text},
        ],
        response_format=gen_completion_format(
            BOOL_DECISION_SCHEMA,
            name='boolean_decision',
        ),
        purpose=purpose,
        context=context,
    )
    content = response.choices[0].message.content if response.choices else ''
    parsed = parse_json(content)
    if isinstance(parsed, dict) and isinstance(parsed.get('decision'), bool):
        return parsed['decision'], content
    return None, content


def decide_bool(
    data_logger,
    *,
    instruction: str,
    payload,
    default: bool = True,
    timeout: int = 15,
    tier: str = MODEL_REASONING_TIER.LOW.value,
    purpose=None,
    context=None,
) -> bool:
    """Evaluate a boolean decision, falling back to `default` on invalid output or error."""
    payload_text = (
        payload
        if isinstance(payload, str)
        else json.dumps(payload, ensure_ascii=False)
    )
    try:
        decision, raw_content = _decide_bool_with_completion(
            data_logger,
            instruction=instruction,
            payload_text=payload_text,
            timeout=timeout,
            tier=tier,
            purpose=purpose,
            context=context,
        )
        if isinstance(decision, bool):
            return decision
        logger.warning(
            'Unexpected boolean decision output %r (purpose=%s); defaulting to %s.',
            raw_content,
            getattr(purpose, 'value', purpose),
            default,
        )
        return default
    except Exception:
        logger.warning(
            'Failed to evaluate boolean decision (purpose=%s); defaulting to %s.',
            getattr(purpose, 'value', purpose),
            default,
            exc_info=True,
        )
        return default
