import json

from seaqa_ai.utils import gen_completion_format, parse_json
from seaqa_ai.utils.constants import LLMCallPurpose

_REANALYSIS_CHECK_PROMPT = (
    'Decide whether a user regeneration instruction requires re-running the '
    'Analysis phase (which can search issues, tickets, and documents and read '
    'records) before regenerating suggestions.\n'
    'Return true when the instruction asks to search, find, look up, '
    'verify, or check external records/documentation/similar tickets/known issues, '
    'or requests an action that requires evidence not present in the existing analysis '
    '(for example, linking to an existing ticket when no verified related_ticket is '
    'available).\n'
    'Return false when the instruction only edits, rewrites, '
    'translates, shortens, changes tone/format, modifies fields (such as title, '
    'priority, labels, type), removes suggestions, or can be satisfied directly from '
    'the existing analysis and current suggestions.\n'
    'When uncertain, prefer true.\n'
    'Return ONLY a JSON object matching the schema: '
    '{"decision": true} or {"decision": false}.'
)

_REANALYSIS_CHECK_SCHEMA = {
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


def evaluate(client, payload, context) -> bool:
    client.timeout = 15
    response = client.completion(
        messages=[
            {'role': 'system', 'content': _REANALYSIS_CHECK_PROMPT},
            {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
        ],
        response_format=gen_completion_format(_REANALYSIS_CHECK_SCHEMA, name='boolean_decision'),
        purpose=LLMCallPurpose.ROUTE_REGENERATION,
        context=context,
    )
    content = response.choices[0].message.content if response.choices else ''
    parsed = parse_json(content)
    if isinstance(parsed, dict) and isinstance(parsed.get('decision'), bool):
        return parsed['decision']
    raise ValueError('Expected a boolean decision in the reanalysis check response.')
