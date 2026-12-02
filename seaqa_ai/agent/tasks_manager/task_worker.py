"""Redis consumer for typed agent tasks."""
import logging
import threading

from redis.exceptions import ConnectionError as NoMQAvailable, ResponseError, TimeoutError

from seaqa_ai.agent.agent_service import AgentService
from seaqa_ai.db.models import ProjectConnection
from seaqa_ai.seadb_models import SchemaTables
from seaqa_ai.utils import now_iso, uuid_str_to_32_chars
from seaqa_ai.utils.constants import ConnectionType

from .constants import AGENT_TASK_QUEUE_NAME, AGENT_TASK_SCHEMA_VERSION
from .serializer import AgentTaskSerializer


logger = logging.getLogger(__name__)

STALE_RUN_ERROR_MESSAGE = 'Interrupted by service restart'
STALE_RUN_BATCH_SIZE = 10


class AgentTaskWorker:
    """Consume current-version task messages and execute their AgentService run."""

    def __init__(self, app, worker_num=3):
        if not isinstance(worker_num, int) or isinstance(worker_num, bool) or worker_num < 1:
            raise ValueError('worker_num must be a positive integer')
        self._app = app
        self._redis_connection = app.redis_client.connection
        self._worker_num = worker_num
        self._should_stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if not self._redis_connection:
            logger.error('Redis is unavailable; agent task worker will not start.')
            return
        if any(thread.is_alive() for thread in self._threads):
            return

        self._should_stop.clear()
        self._fail_stale_running_runs()
        if self._should_stop.is_set():
            return

        self._threads = [
            threading.Thread(
                target=self._consume_loop,
                name=f'agent_task_worker_{index}',
                daemon=True,
            )
            for index in range(self._worker_num)
        ]
        for thread in self._threads:
            thread.start()
        logger.info('Agent task worker started with %s threads', self._worker_num)

    def stop(self) -> None:
        self._should_stop.set()
        for thread in self._threads:
            thread.join(timeout=2)
        self._threads = []
        logger.info('Agent task worker stopped')

    def _fail_stale_running_runs(self, started_before: str | None = None) -> int:
        """Mark leftover 'running' agent_runs started before startup as 'failed'."""
        runs_table = SchemaTables.AGENT_RUNS.table_name()
        cutoff = started_before or now_iso()
        sql = (
            f"SELECT `_pk` FROM `{runs_table}` "
            f"WHERE `status` = 'running' AND `started_at` < '{cutoff}' "
            f"LIMIT 0, {STALE_RUN_BATCH_SIZE}"
        )
        total_updated = 0
        for project in self._app.seaqa_db.get_all_projects():
            if self._should_stop.is_set():
                break
            project_uuid = project.get('uuid') if isinstance(project, dict) else None
            if not project_uuid:
                continue
            try:
                while True:
                    result = self._app.seadb_service.query_rows(project_uuid, sql) or {}
                    rows = result.get('results') or []
                    pks = [int(row['_pk']) for row in rows if row.get('_pk') is not None]
                    if not pks:
                        break
                    finished_at = now_iso()
                    updates = [
                        {
                            'pk': pk,
                            'row': {
                                'status': 'failed',
                                'finished_at': finished_at,
                                'error_message': STALE_RUN_ERROR_MESSAGE,
                                'suggestions_status': 'failed',
                            },
                        }
                        for pk in pks
                    ]
                    self._app.seadb_service.update_rows(project_uuid, runs_table, updates)
                    total_updated += len(pks)
                    logger.warning(
                        'Marked %d stale running agent run(s) as failed on startup: '
                        'project=%s run_ids=%s',
                        len(pks),
                        project_uuid,
                        pks,
                    )
                    if len(rows) < STALE_RUN_BATCH_SIZE:
                        break
            except Exception:
                logger.warning(
                    'Failed to clean stale running agent runs for project %s',
                    project_uuid,
                    exc_info=True,
                )
        return total_updated

    def _consume_loop(self) -> None:
        while not self._should_stop.is_set():
            try:
                message = self._redis_connection.brpop(AGENT_TASK_QUEUE_NAME, timeout=30)
                if message is None:
                    continue
                _, payload = message
                self._process_payload(payload)
            except (ResponseError, NoMQAvailable, TimeoutError) as error:
                logger.error('Redis failure in agent task worker: %s', error)
                self._should_stop.wait(1)
            except Exception:
                logger.exception('Unexpected agent task worker failure')
                self._should_stop.wait(1)

    def _process_payload(self, payload) -> None:
        try:
            task = AgentTaskSerializer.deserialize(payload)
        except (UnicodeDecodeError, ValueError, TypeError, KeyError):
            logger.warning('Dropping malformed agent task payload', exc_info=True)
            return

        if task.schema_version != AGENT_TASK_SCHEMA_VERSION:
            logger.warning(
                'Dropping unsupported agent task schema: task_id=%s version=%s',
                task.task_id,
                task.schema_version,
            )
            return

        project = self._app.seaqa_db.get_project_by_uuid(task.project_uuid)
        if not project:
            logger.warning(
                'Dropping agent task for missing project: task_id=%s project=%s',
                task.task_id,
                task.project_uuid,
            )
            return
        if not self._app.seaqa_db.is_agent_enabled(project):
            logger.info(
                'Skipping agent task because the agent is disabled: task_id=%s project=%s',
                task.task_id,
                task.project_uuid,
            )
            return

        project = self._build_agent_project_context(project)

        try:
            AgentService(self._app, project).run(task)
        except Exception:
            logger.exception(
                'Agent task failed: task_id=%s project=%s trigger=%s:%s',
                task.task_id,
                task.project_uuid,
                task.trigger_event.source_type,
                task.trigger_event.record_id,
            )

    def _build_agent_project_context(self, project):
        project = dict(project)
        project_uuid = uuid_str_to_32_chars(project['uuid'])
        connection_types = {
            'document_connections': ConnectionType.get_document_connection_types(),
            'issue_connections': ConnectionType.get_issue_connection_types(),
            'task_connections': ConnectionType.get_task_connection_types(),
        }
        with self._app.db_session_class() as db_session:
            for context_key, types in connection_types.items():
                project[context_key] = (
                    ProjectConnection.get_connections_by_project_and_types(
                        db_session, project_uuid, types,
                    )
                    if types else []
                )
        return project
