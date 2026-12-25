import json

from seaqa_ai.agent.utils.ai_service.prompts import REANALYSIS_CHECK_PROMPT
from seaqa_ai.agent.utils.ai_service.schemas import REANALYSIS_CHECK_SCHEMA
from seaqa_ai.utils import gen_completion_format, parse_json
from seaqa_ai.utils.constants import LLMCallPurpose


def evaluate(client, payload, context) -> bool:
    client.timeout = 15
    response = client.completion(
        messages=[
            {
                'role': 'system',
                'content': (
                    f'{REANALYSIS_CHECK_PROMPT}\n'
                    'Return ONLY a JSON object matching the schema: '
                    '{"decision": true} or {"decision": false}.'
                ),
            },
            {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
        ],
        response_format=gen_completion_format(REANALYSIS_CHECK_SCHEMA, name='boolean_decision'),
        purpose=LLMCallPurpose.ROUTE_REGENERATION,
        context=context,
    )
    content = response.choices[0].message.content if response.choices else ''
    parsed = parse_json(content)
    if isinstance(parsed, dict) and isinstance(parsed.get('decision'), bool):
        return parsed['decision']
    raise ValueError('Expected a boolean decision in the reanalysis check response.')
