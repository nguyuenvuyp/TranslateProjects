from __future__ import annotations

import uuid

from sqlalchemy import select

from .config import Settings
from .platform_db import ChatMessage, ChatSession, PlatformDatabase, TranslationJob, utc_now
from .rag import RagService


class ChatService:
    def __init__(self, database: PlatformDatabase, rag: RagService):
        self.database = database
        self.rag = rag

    def create_session(
        self, *, tenant_id: str, created_by: str, job_id: str | None, title: str
    ) -> ChatSession:
        with self.database.session() as session:
            if job_id:
                job = session.get(TranslationJob, job_id)
                if job is None or job.tenant_id != tenant_id or not job.final_ready:
                    raise ValueError("Chat requires a final-ready job in the same tenant.")
            chat = ChatSession(
                id=str(uuid.uuid4()), tenant_id=tenant_id, created_by=created_by,
                job_id=job_id, title=(title.strip() or "Document chat")[:240],
            )
            session.add(chat)
            return chat

    def get_session(self, session_id: str, tenant_id: str) -> tuple[ChatSession, list[ChatMessage]]:
        with self.database.session() as session:
            chat = session.get(ChatSession, session_id)
            if chat is None or chat.tenant_id != tenant_id:
                raise KeyError(session_id)
            messages = list(session.scalars(
                select(ChatMessage).where(ChatMessage.session_id == session_id)
                .order_by(ChatMessage.id)
            ))
            return chat, messages

    def send_message(
        self,
        *,
        session_id: str,
        tenant_id: str,
        question: str,
        generate_answer: bool,
    ) -> tuple[ChatMessage, ChatMessage, list[dict]]:
        chat, history = self.get_session(session_id, tenant_id)
        passages = self.rag.retrieve(
            question, job_id=chat.job_id, tenant_id=tenant_id, top_k=5
        )
        recent = history[-8:]
        history_text = "\n".join(f"{item.role}: {item.content}" for item in recent)
        if generate_answer:
            augmented = (
                f"CONVERSATION HISTORY:\n{history_text}\n\nCURRENT QUESTION:\n{question}"
                if history_text else question
            )
            answer = self.rag.answer(
                augmented, passages, Settings.load(require_key=True)
            )
            answer_text = answer.answer
            citations = answer.citations
        else:
            answer_text = "\n\n".join(item.text for item in passages)
            citations = [item.citation for item in passages]
        with self.database.session() as session:
            user_message = ChatMessage(
                session_id=session_id, role="user", content=question, citations=[]
            )
            assistant_message = ChatMessage(
                session_id=session_id, role="assistant", content=answer_text,
                citations=citations,
            )
            session.add_all([user_message, assistant_message])
            stored_chat = session.get(ChatSession, session_id)
            if stored_chat is not None:
                stored_chat.updated_at = utc_now()
            session.flush()
            return user_message, assistant_message, [item.__dict__ for item in passages]
