"""Kafka Worker Consumer for asynchronous chatbot request processing.

Consumes chat requests from Kafka, enforces durable idempotency, executes RAG pipeline,
validates fencing tokens on completion writes, and commits Kafka offsets only after durable DB effects.
"""

import asyncio
import json
from typing import Any, Optional
from aiokafka import AIOKafkaConsumer, OffsetAndMetadata, TopicPartition
from app.core.config import settings
from app.db.connection import get_db_connection, get_db_transaction
from app.schemas.request import ChatMessage, ChatRequest
from app.schemas.response import ChatResponse
from app.services.chatbot import ChatbotService
from app.providers.mock_llm import MockLLMProvider
from app.db.repositories.checkpoint_repo import StaleWorkerFencingError, IncompatibleCheckpointError
from app.core.redis import DistributedWorkerLease, RedisLeaseError, get_redis_client
from app.core.errors import ErrorCategory, classify_error, calculate_backoff_seconds
from app.services.retry_manager import RetryManager
from app.utils.logging import logger


class ChatKafkaConsumer:
    """Consumer processing asynchronous chat jobs with manual offset commits."""

    def __init__(
        self,
        bootstrap_servers: Optional[str] = None,
        consumer: Optional[AIOKafkaConsumer] = None,
        chatbot_service: Optional[ChatbotService] = None,
        redis_client: Optional[Any] = None,
    ) -> None:
        self.bootstrap_servers = bootstrap_servers or settings.KAFKA_BOOTSTRAP_SERVERS
        self.consumer = consumer
        self._owns_consumer = consumer is None
        self.chatbot_service = chatbot_service or ChatbotService(llm_provider=MockLLMProvider())
        self.redis_client = redis_client
        self._running = False
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        """Initializes and connects the AIOKafkaConsumer."""
        if self.consumer is None:
            logger.info(
                "Initializing AIOKafkaConsumer for topics '%s', '%s'...",
                settings.KAFKA_TOPIC_REQUESTS,
                settings.KAFKA_TOPIC_RETRY,
            )
            self.consumer = AIOKafkaConsumer(
                settings.KAFKA_TOPIC_REQUESTS,
                settings.KAFKA_TOPIC_RETRY,
                bootstrap_servers=self.bootstrap_servers,
                group_id=settings.KAFKA_CONSUMER_GROUP,
                enable_auto_commit=False,
                auto_offset_reset="earliest",
            )
            await self.consumer.start()
            logger.info(
                "AIOKafkaConsumer started and subscribed to '%s' and '%s'.",
                settings.KAFKA_TOPIC_REQUESTS,
                settings.KAFKA_TOPIC_RETRY,
            )

    async def stop(self) -> None:
        """Gracefully halts the consumer loop and closes the Kafka connection."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

        if self.consumer and self._owns_consumer:
            logger.info("Stopping AIOKafkaConsumer...")
            await self.consumer.stop()
            self.consumer = None
            logger.info("AIOKafkaConsumer stopped.")

    async def process_single_message(self, msg) -> bool:
        """Processes an incoming Kafka message with durable idempotency and guarded writes.

        Returns:
            True if message was successfully processed or deduplicated and offset can be committed;
            False if processing failed and offset should NOT be committed.
        """
        try:
            raw_val = msg.value.decode("utf-8")
            payload = json.loads(raw_val)
        except Exception as exc:
            logger.error("Failed to decode message on %s[%d] offset %d: %s", msg.topic, msg.partition, msg.offset, exc)
            # Malformed message cannot be processed; commit to prevent poison pill loop
            await self._commit_offset(msg)
            return True

        request_id = payload.get("request_id")
        user_id = payload.get("user_id")
        query = payload.get("query")

        if not request_id or not user_id or not query:
            logger.error("Missing mandatory fields in message: %s", payload)
            await self._commit_offset(msg)
            return True

        logger.info(
            "Consuming chat request_id='%s', user_id='%s' from %s[%d]@%d",
            request_id,
            user_id,
            msg.topic,
            msg.partition,
            msg.offset,
        )

        # 1. Inspect current state in PostgreSQL
        async with get_db_connection() as conn:
            req_row = await conn.fetchrow(
                "SELECT status, fencing_generation, final_answer FROM chat_requests WHERE request_id = $1",
                request_id,
            )

        if not req_row:
            logger.warning("Request '%s' not found in chat_requests table. Skipping.", request_id)
            await self._commit_offset(msg)
            return True

        # Idempotency check: If already completed, commit offset and skip RAG execution
        if req_row["status"] == "completed":
            logger.info(
                "Duplicate delivery detected: request_id='%s' is already completed. Committing offset without re-running.",
                request_id,
            )
            await self._commit_offset(msg)
            return True

        # 2. Acquire Redis distributed worker lease (with heartbeat & hard deadline)
        lease = DistributedWorkerLease(
            request_id=request_id,
            redis_client=self.redis_client or get_redis_client(),
        )
        try:
            acquired = await lease.acquire()
        except RedisLeaseError as r_err:
            logger.error(
                "Redis unavailable for worker lease on request '%s': %s. Failing closed.",
                request_id,
                r_err,
            )
            return False  # Fail closed: do not process concurrently without lease protection

        if not acquired:
            logger.warning(
                "Request '%s' is already actively owned by another worker lease. Skipping duplicate run.",
                request_id,
            )
            return True

        try:
            # 3. Atomically allocate fencing generation and transition to 'processing'
            fencing_token = 0
            async with get_db_transaction() as conn:
                update_res = await conn.fetchrow(
                    """
                    UPDATE chat_requests
                    SET fencing_generation = fencing_generation + 1,
                        status = 'processing',
                        updated_at = CURRENT_TIMESTAMP
                    WHERE request_id = $1
                      AND status IN ('queued', 'retry_scheduled', 'processing')
                    RETURNING fencing_generation
                    """,
                    request_id,
                )
                if not update_res:
                    logger.warning("Could not claim request '%s' (status changed).", request_id)
                    await self._commit_offset(msg)
                    return True
                fencing_token = update_res["fencing_generation"]

            # 4. Reconstruct ChatRequest and execute RAG pipeline
            history = [ChatMessage(**m) for m in payload.get("history", [])] if payload.get("history") else None
            chat_request = ChatRequest(
                request_id=request_id,
                user_id=user_id,
                conversation_id=payload.get("conversation_id"),
                application_id=payload.get("application_id", "quickai"),
                query=query,
                history=history,
                user_info=payload.get("user_info"),
            )

            try:
                async with get_db_connection() as cp_conn:
                    rag_response: ChatResponse = await self.chatbot_service.process_chat_request(
                        chat_request,
                        checkpoint_conn=cp_conn,
                        fencing_generation=fencing_token,
                    )
            except StaleWorkerFencingError as exc:
                logger.warning(
                    "Stale worker write blocked by fencing token during stage execution: request_id='%s', fencing_token=%d. Error: %s",
                    request_id,
                    fencing_token,
                    exc,
                )
                # A newer worker has claimed this request. Commit offset and cease processing.
                await self._commit_offset(msg)
                return True
            except Exception as exc:
                logger.exception("Error executing RAG pipeline for request '%s': %s", request_id, exc)
                # 1. Classify error
                is_transient, error_cat, sanitized_msg = classify_error(exc)

                # 2. Fetch current retry count
                async with get_db_connection() as conn:
                    req_stat = await conn.fetchrow(
                        "SELECT retry_count FROM chat_requests WHERE request_id = $1",
                        request_id,
                    )
                    current_retries = req_stat["retry_count"] if req_stat else 0

                # 3. Transient & under retry bound -> Schedule delayed retry
                if is_transient and current_retries < settings.MAX_INFRA_RETRIES:
                    delay = calculate_backoff_seconds(current_retries + 1)
                    async with get_db_transaction() as conn:
                        await RetryManager.schedule_retry(
                            conn=conn,
                            request_id=request_id,
                            current_retry_count=current_retries,
                            error_category=error_cat.value if hasattr(error_cat, "value") else str(error_cat),
                            error_message=sanitized_msg,
                            payload=payload,
                            backoff_seconds=delay,
                        )
                    logger.info(
                        "Scheduled retry %d/%d for request '%s' in %.2fs (category='%s'). Committing consumer offset.",
                        current_retries + 1,
                        settings.MAX_INFRA_RETRIES,
                        request_id,
                        delay,
                        error_cat,
                    )
                else:
                    # Permanent failure OR retries exhausted -> Handoff to DLQ
                    final_cat = (
                        ErrorCategory.EXHAUSTED_RETRIES.value
                        if is_transient
                        else (error_cat.value if hasattr(error_cat, "value") else str(error_cat))
                    )
                    async with get_db_transaction() as conn:
                        await RetryManager.handoff_to_dlq(
                            conn=conn,
                            request_id=request_id,
                            retry_count=current_retries,
                            error_category=final_cat,
                            error_message=sanitized_msg,
                            payload=payload,
                        )
                    logger.warning(
                        "Request '%s' routed to DLQ (category='%s', retries=%d). Committing consumer offset.",
                        request_id,
                        final_cat,
                        current_retries,
                    )

                    # Publish failure notification to Redis Pub/Sub bridge
                    try:
                        r_client = self.redis_client or get_redis_client()
                        if r_client:
                            fail_notif = {
                                "event_id": f"evt_notif_fail_{request_id}_{current_retries}",
                                "request_id": request_id,
                                "user_id": user_id,
                                "conversation_id": payload.get("conversation_id"),
                                "status": "failed",
                                "error_category": final_cat,
                                "error_message": sanitized_msg,
                            }
                            await r_client.publish(
                                settings.REDIS_CHANNEL_NOTIFICATIONS,
                                json.dumps(fail_notif),
                            )
                            logger.info("Published DLQ failure notification for '%s' to Redis Pub/Sub.", request_id)
                    except Exception as pub_exc:
                        logger.warning("Failed to publish Redis failure notification for '%s': %s", request_id, pub_exc)

                # Commit consumer offset after durable DB retry/DLQ handoff
                await self._commit_offset(msg)
                return True

            # 5. Atomically persist final answer and delivery notification guarded by fencing token
            sources_json = json.dumps([s.model_dump() for s in rag_response.sources])
            eval_json = json.dumps(rag_response.evaluation.model_dump()) if rag_response.evaluation else None
            notification_event_id = f"evt_notif_{request_id}_{fencing_token}"
            notification_payload = {
                "event_id": notification_event_id,
                "request_id": request_id,
                "user_id": user_id,
                "conversation_id": payload.get("conversation_id"),
                "status": rag_response.status,
                "answer": rag_response.answer,
                "answer_preview": rag_response.answer[:100],
                "sources": [s.model_dump() for s in rag_response.sources],
                "evaluation": rag_response.evaluation.model_dump() if rag_response.evaluation else None,
            }

            async with get_db_transaction() as conn:
                res = await conn.execute(
                    """
                    UPDATE chat_requests
                    SET status = 'completed',
                        final_answer = $2,
                        final_sources_json = $3,
                        final_evaluation_json = $4,
                        retry_count = $5,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE request_id = $1 AND fencing_generation = $6
                    """,
                    request_id,
                    rag_response.answer,
                    sources_json,
                    eval_json,
                    rag_response.retry_count,
                    fencing_token,
                )

                # Check if write was rejected by PostgreSQL fencing guard
                if res == "UPDATE 0":
                    logger.warning(
                        "Stale worker write blocked by fencing token: request_id='%s', fencing_token=%d. Aborting commit.",
                        request_id,
                        fencing_token,
                    )
                    return False

                # Insert delivery notification into outbox
                await conn.execute(
                    """
                    INSERT INTO chat_outbox (event_id, request_id, topic, payload)
                    VALUES ($1, $2, $3, $4)
                    """,
                    notification_event_id,
                    request_id,
                    settings.KAFKA_TOPIC_NOTIFICATIONS,
                    json.dumps(notification_payload),
                )

            logger.info(
                "Request '%s' durably completed in PostgreSQL with fencing_token=%d. Committing Kafka offset.",
                request_id,
                fencing_token,
            )

            # Publish completion notification to Redis Pub/Sub bridge
            try:
                r_client = self.redis_client or get_redis_client()
                if r_client:
                    await r_client.publish(
                        settings.REDIS_CHANNEL_NOTIFICATIONS,
                        json.dumps(notification_payload),
                    )
                    logger.info("Published completion notification for '%s' to Redis Pub/Sub.", request_id)
            except Exception as pub_exc:
                logger.warning("Failed to publish Redis completion notification for '%s': %s", request_id, pub_exc)

            # 6. Commit Kafka offset ONLY after DB write is durably committed
            await self._commit_offset(msg)
            return True
        finally:
            await lease.release()
 

    async def _commit_offset(self, msg) -> None:
        """Manually commits consumer offset for the processed message."""
        if self.consumer:
            tp = TopicPartition(msg.topic, msg.partition)
            om = OffsetAndMetadata(msg.offset + 1, "")
            await self.consumer.commit({tp: om})
            logger.debug("Committed offset %s[%d]@%d", msg.topic, msg.partition, msg.offset + 1)

    async def run_loop(self) -> None:
        """Continuous consumer poll and dispatch loop."""
        self._running = True
        logger.info("Kafka consumer loop started.")

        while self._running:
            try:
                # Poll messages with a bounded timeout
                records = await self.consumer.getmany(timeout_ms=1000, max_records=10)
                for tp, messages in records.items():
                    for msg in messages:
                        if not self._running:
                            break
                        await self.process_single_message(msg)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Error in Kafka consumer loop: %s", exc)
                await asyncio.sleep(1.0)

    def start_background(self) -> asyncio.Task:
        """Launches the consumer loop as an asyncio background task."""
        self._task = asyncio.create_task(self.run_loop())
        return self._task