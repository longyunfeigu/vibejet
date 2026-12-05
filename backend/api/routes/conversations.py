"""Conversation and AgentConfig CRUD routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from api.dependencies import get_conversation_service, get_current_user
from api.utils.params import FilterText, PageNumber, ResourceId
from application.dto import (
    DB_INT_MAX,
    AgentConfigDTO,
    ConversationDTO,
    CreateAgentConfigDTO,
    CreateConversationDTO,
    DeletedResourceDTO,
    MessageDTO_Agent,
    RunDTO,
    UpdateAgentConfigDTO,
    UpdateConversationDTO,
    UserDTO,
)
from application.services.conversation_service import ConversationApplicationService
from core.config import settings
from core.i18n import t
from core.response import PaginatedData
from core.response import Response as ApiResponse
from core.response import paginated_response, success_response

# 认证闸门：所有端点要求登录；conversation 端点强制 owner 归属（越权 404），
# agent-configs 是共享配置资源，不做 owner 归属（见 docs/project/data/conversation.md「归属语义」）
router = APIRouter(tags=["对话管理"], dependencies=[Depends(get_current_user)])


# ── Conversations ──────────────────────────────────────────────────


@router.post(
    "/conversations",
    summary="创建对话",
    response_model=ApiResponse[ConversationDTO],
)
async def create_conversation(
    payload: CreateConversationDTO,
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    conv = await service.create_conversation(payload, owner_id=current_user.id)
    return success_response(conv, message=t("ok"))


@router.get(
    "/conversations",
    summary="对话列表",
    response_model=ApiResponse[PaginatedData[ConversationDTO]],
)
async def list_conversations(
    page: PageNumber = 1,
    size: int = Query(default=settings.DEFAULT_PAGE_SIZE, ge=1, le=settings.MAX_PAGE_SIZE),
    status: FilterText | None = Query(default=None),
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    skip = (page - 1) * size
    items, total = await service.list_conversations(
        owner_id=current_user.id, status=status, skip=skip, limit=size
    )
    return paginated_response(items=items, total=total, page=page, size=size)


@router.get(
    "/conversations/{conversation_id}",
    summary="对话详情",
    response_model=ApiResponse[ConversationDTO],
)
async def get_conversation(
    conversation_id: ResourceId,
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    conv = await service.get_conversation(conversation_id, owner_id=current_user.id)
    return success_response(conv, message=t("ok"))


@router.patch(
    "/conversations/{conversation_id}",
    summary="更新对话",
    response_model=ApiResponse[ConversationDTO],
)
async def update_conversation(
    conversation_id: ResourceId,
    payload: UpdateConversationDTO,
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    conv = await service.update_conversation(conversation_id, payload, owner_id=current_user.id)
    return success_response(conv, message=t("ok"))


@router.delete(
    "/conversations/{conversation_id}",
    summary="删除对话（软删除）",
    response_model=ApiResponse[DeletedResourceDTO],
)
async def delete_conversation(
    conversation_id: ResourceId,
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    await service.delete_conversation(conversation_id, owner_id=current_user.id)
    return success_response(DeletedResourceDTO(id=conversation_id), message=t("ok"))


@router.get(
    "/conversations/{conversation_id}/messages",
    summary="消息历史",
    response_model=ApiResponse[PaginatedData[MessageDTO_Agent]],
)
async def list_messages(
    conversation_id: ResourceId,
    page: PageNumber = 1,
    size: int = Query(default=100, ge=1, le=500),
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    skip = (page - 1) * size
    items, total = await service.list_messages(
        conversation_id, owner_id=current_user.id, skip=skip, limit=size
    )
    return paginated_response(items=items, total=total, page=page, size=size)


@router.get(
    "/conversations/{conversation_id}/runs",
    summary="Run 列表",
    response_model=ApiResponse[list[RunDTO]],
)
async def list_runs(
    conversation_id: ResourceId,
    skip: int = Query(0, ge=0, le=DB_INT_MAX),
    limit: int = Query(50, ge=1, le=100),
    current_user: UserDTO = Depends(get_current_user),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    items = await service.list_runs(
        conversation_id, owner_id=current_user.id, skip=skip, limit=limit
    )
    return success_response(items, message=t("ok"))


# ── Agent Configs ──────────────────────────────────────────────────


@router.post(
    "/agent-configs",
    summary="创建 Agent 配置",
    response_model=ApiResponse[AgentConfigDTO],
)
async def create_agent_config(
    payload: CreateAgentConfigDTO,
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    config = await service.create_agent_config(payload)
    return success_response(config, message=t("ok"))


@router.get(
    "/agent-configs",
    summary="Agent 配置列表",
    response_model=ApiResponse[PaginatedData[AgentConfigDTO]],
)
async def list_agent_configs(
    page: PageNumber = 1,
    size: int = Query(default=settings.DEFAULT_PAGE_SIZE, ge=1, le=settings.MAX_PAGE_SIZE),
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    skip = (page - 1) * size
    items, total = await service.list_agent_configs(skip=skip, limit=size)
    return paginated_response(items=items, total=total, page=page, size=size)


@router.get(
    "/agent-configs/{config_id}",
    summary="Agent 配置详情",
    response_model=ApiResponse[AgentConfigDTO],
)
async def get_agent_config(
    config_id: ResourceId,
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    config = await service.get_agent_config(config_id)
    return success_response(config, message=t("ok"))


@router.patch(
    "/agent-configs/{config_id}",
    summary="更新 Agent 配置",
    response_model=ApiResponse[AgentConfigDTO],
)
async def update_agent_config(
    config_id: ResourceId,
    payload: UpdateAgentConfigDTO,
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    config = await service.update_agent_config(config_id, payload)
    return success_response(config, message=t("ok"))


@router.delete(
    "/agent-configs/{config_id}",
    summary="删除 Agent 配置",
    response_model=ApiResponse[DeletedResourceDTO],
)
async def delete_agent_config(
    config_id: ResourceId,
    service: ConversationApplicationService = Depends(get_conversation_service),
):
    await service.delete_agent_config(config_id)
    return success_response(DeletedResourceDTO(id=config_id), message=t("ok"))
