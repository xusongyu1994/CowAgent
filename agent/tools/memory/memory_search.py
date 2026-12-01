"""
Memory search tool

Allows agents to search their memory using semantic and keyword search
"""

from typing import Dict, Any, Optional
from agent.tools.base_tool import BaseTool


class MemorySearchTool(BaseTool):
    """Tool for searching agent memory"""
    
    name: str = "memory_search"
    description: str = (
        "Search agent's long-term memory using semantic and keyword search. "
        "Use this to recall past conversations, preferences, and knowledge."
    )
    params: dict = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Search query (can be natural language question or keywords)"
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of results to return (default: 10)",
                "default": 10
            },
            "min_score": {
                "type": "number",
                "description": "Minimum relevance score (0-1, default: 0.1)",
                "default": 0.1
            }
        },
        "required": ["query"]
    }
    
    def __init__(self, memory_manager, user_id: Optional[str] = None):
        """
        Initialize memory search tool
        
        Args:
            memory_manager: MemoryManager instance
            user_id: Optional user ID for scoped search
        """
        super().__init__()
        self.memory_manager = memory_manager
        self.user_id = user_id

        from config import conf
        if conf().get("knowledge", True):
            self.description = (
                "Search agent's long-term memory and knowledge base using semantic and keyword search. "
                "Use this to recall past conversations, preferences, and knowledge pages."
            )
    
    def execute(self, args: dict):
        """
        Execute memory search
        
        Args:
            args: Dictionary with query, max_results, min_score
            
        Returns:
            ToolResult with formatted search results
        """
        from agent.tools.base_tool import ToolResult
        import asyncio
        
        query = args.get("query")
        max_results = args.get("max_results", 10)
        min_score = args.get("min_score", 0.1)
        
        if not query:
            return ToolResult.fail("Error: query parameter is required")
        
        try:
            # Run async search in sync context
            results = asyncio.run(self.memory_manager.search(
                query=query,
                user_id=self.user_id,
                max_results=max_results,
                min_score=min_score,
                include_shared=True
            ))

            # 知识库文件夹权限在结果层过滤：未授权用户仍可检索自己的记忆，
            # 只是看不到 knowledge/<未授权文件夹>/... 的片段。
            results = self._filter_knowledge_results(results)
            
            if not results:
                # Return clear message that no memories exist yet
                # This prevents infinite retry loops
                return ToolResult.success(
                    f"No memories found for '{query}'. "
                    f"This is normal if no memories have been stored yet. "
                    f"You can store new memories by writing to MEMORY.md or memory/YYYY-MM-DD.md files."
                )
            
            # Format results
            output = [f"Found {len(results)} relevant memories:\n"]

            # The knowledge section of the prompt names this root too, but it is
            # skipped entirely when there is no index.md, and these paths are
            # useless to a reader who does not know what they are relative to.
            hint = self._knowledge_root_hint(results)
            if hint:
                output.append(hint)
            
            for i, result in enumerate(results, 1):
                output.append(f"\n{i}. {result.path} (lines {result.start_line}-{result.end_line})")
                output.append(f"   Score: {result.score:.3f}")
                output.append(f"   Snippet: {result.snippet}")
            
            return ToolResult.success("\n".join(output))
            
        except Exception as e:
            return ToolResult.fail(f"Error searching memory: {str(e)}")

    def _current_user_id(self) -> Optional[str]:
        """当前用户 ID：优先用初始化时传入的，其次取 Agent 运行时注入的上下文。"""
        if self.user_id:
            return self.user_id
        agent = getattr(self, "context", None)
        return getattr(agent, "current_user_id", None)

    def _filter_knowledge_results(self, results):
        """按当前用户的知识库文件夹权限过滤 knowledge/ 命中。

        权限未启用、管理员（['*']）或识别不到用户时不过滤，与工具执行前
        的校验口径保持一致；未授权用户只失去知识库片段，记忆检索不受影响。
        """
        try:
            from common.permission_checker import (
                get_user_accessible_folders,
                is_permissions_enabled,
            )

            if not is_permissions_enabled():
                return results

            user_id = self._current_user_id()
            if not user_id:
                return results

            folders = get_user_accessible_folders(user_id)
            if folders == ['*']:
                return results

            allowed = set(folders)
            kept = []
            for result in results:
                path = str(getattr(result, "path", "") or "").replace("\\", "/")
                if path.startswith("knowledge/"):
                    parts = path.split("/", 2)
                    folder = parts[1] if len(parts) > 1 else ""
                    if folder not in allowed:
                        continue
                kept.append(result)
            return kept
        except Exception as e:
            from common.log import logger
            logger.error(f"[MemorySearch] 知识库权限过滤失败: {e}")
            return results

    def _knowledge_root_hint(self, results) -> Optional[str]:
        """Where the "knowledge/..." paths below actually live, when that is not
        under the workspace every other tool resolves against.

        An Agent with no knowledge/ of its own reads the shared copy, so these
        paths are relative to the shared root. Said once for the whole result
        set rather than per hit, and only when the two roots differ, so the
        common single-Agent install sees nothing new.
        """
        if not any(str(r.path).startswith("knowledge/") for r in results):
            return None
        try:
            import os
            from common import state_dir

            workspace = str(self.memory_manager.config.get_workspace())
            root = str(state_dir.knowledge_dir(base=workspace))
            own = os.path.join(workspace, "knowledge")
            if os.path.realpath(root) == os.path.realpath(own):
                return None
            return f'("knowledge/..." below is relative to {root})\n'
        except Exception:
            return None
