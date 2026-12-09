"""飞书文档列表：Drive 云盘 / Wiki 文档（user 级 TTL 缓存 + 频控冷却）。

- Drive：根目录 / 任意文件夹的本人文件列表（owner_id 过滤 + 自动翻页节流），
  元数据接口补全访问链接（官方 /drive/v1/files 不承诺返回 url）；
- Wiki：只使用节点接口 GET /wiki/v2/spaces/{space_id}/nodes（space_id=
  my_library 即「我的文档库」），不再调用易触发用户级频控惩罚的
  /wiki/v2/spaces 空间列表接口；子级逐层懒加载，不做全量递归。

缓存按 (user, kind, sub) 2 分钟隔离：命中完全不调飞书 API；force=True
（前端点刷新）跳过缓存读取强制回源，拉取后仍回写缓存。频控冷却期内直接
抛错（不消耗飞书配额，让分钟级窗口得以静默重置）。
"""
import logging
import time
from typing import Any, Dict, List, Tuple

from ._http import (
    FeishuRateLimitError,
    _assert_not_blocked,
    _cache_get,
    _cache_set,
    _mark_blocked,
    api_get,
    api_post_json,
    call_with_rate_limit_wait,
)
from .auth import _get_open_id, get_user_token

# 与 _http 同名的 logger（getLogger 返回同一实例），日志统一归到 "feishu" 域
logger = logging.getLogger("feishu")


def drive_files_for_user(user_id: str,
                         force: bool = False
                         ) -> Tuple[List[Dict[str, Any]], bool]:
    """@description: 当前用户云盘根目录下的本人文档列表。
    命中缓存（2 分钟）直接返回、完全不调飞书 API；force=True（前端点刷新）
    跳过缓存读取强制回源，拉取后仍回写缓存。
    频控冷却期内直接抛错（不消耗飞书配额）。
    返回 (文件列表, 是否命中缓存)，前端据此展示「缓存/实时」标记。
    """
    if not force:
        cached = _cache_get("drive_files", user_id)
        if cached is not None:
            return cached, True

    def _fetch() -> List[Dict[str, Any]]:
        _assert_not_blocked(user_id)
        try:
            token = get_user_token(user_id)
            openid = _get_open_id(user_id, token)
            root = get_drive_root_folder_token(token)
            files = drive_file_list(token, root, openid)
        except FeishuRateLimitError:
            _mark_blocked(user_id)
            raise
        _backfill_drive_urls(token, files)
        return files

    files = call_with_rate_limit_wait(user_id, _fetch)
    _cache_set("drive_files", user_id, files)
    return files, False


def drive_children_for_user(user_id: str, folder_token: str,
                            force: bool = False
                            ) -> Tuple[List[Dict[str, Any]], bool]:
    """@description: 拉指定云盘文件夹下的本人文件（前端展开文件夹行时懒加载）。
    与根目录列表同构：/drive/v1/files + owner_id 过滤 + 自动翻页节流，
    按 (user, folder) 2 分钟缓存；force=True 跳过缓存强制回源。
    频控冷却期内直接抛错（不消耗飞书配额）。
    返回 (文件列表, 是否命中缓存)，前端据此展示「缓存/实时」标记。
    """
    cache_sub = f"folder:{folder_token}"
    if not force:
        cached = _cache_get("drive_files", user_id, sub=cache_sub)
        if cached is not None:
            return cached, True

    def _fetch() -> List[Dict[str, Any]]:
        _assert_not_blocked(user_id)
        try:
            token = get_user_token(user_id)
            openid = _get_open_id(user_id, token)
            files = drive_file_list(token, folder_token, openid)
        except FeishuRateLimitError:
            _mark_blocked(user_id)
            raise
        _backfill_drive_urls(token, files)
        return files

    files = call_with_rate_limit_wait(user_id, _fetch)
    _cache_set("drive_files", user_id, files, sub=cache_sub)
    return files, False


def get_drive_root_folder_token(token: str) -> str:
    """@description: 拿当前用户云盘「我的空间」根目录 token（列表遍历入口）。"""
    data = api_get(token, "/drive/explorer/v2/root_folder/meta",
                   label="drive_root").get("data") or {}
    # 不同版本响应字段为 token / root_folder_token，做兼容
    return data.get("token") or data.get("root_folder_token") or ""


def drive_file_list(token: str, folder_token: str,
                    owner_id: str) -> List[Dict[str, Any]]:
    """@description: 平铺拉根目录下文件（自动翻页 + 节流），
    只保留本人（owner_id）的文件。
    """
    page_token = ""
    result: List[Dict[str, Any]] = []
    while True:
        params: Dict[str, Any] = {
            "folder_token": folder_token,
            "page_size": 50,
        }
        if page_token:
            params["page_token"] = page_token
        data = (api_get(token, "/drive/v1/files", params=params,
                        label="drive_list").get("data") or {})
        result.extend(f for f in data.get("files", [])
                      if f.get("owner_id") == owner_id)
        page_token = data.get("page_token", "")
        if not page_token:
            break
        time.sleep(0.15)  # 节流防限流
    return result


def drive_batch_query_urls(token: str, file_tokens: List[str]) -> Dict[str, str]:
    """@description: 批量元数据接口 POST /drive/v1/metas/batch_query
    （with_url=true）补全清单接口不保证返回的访问链接——官方文档明确
    /drive/v1/files 不承诺返回 url，folder 类型必然为空。
    一次最多 200 个 token，超出自动分批 + 节流；返回 {token: url}。
    """
    out: Dict[str, str] = {}
    for start in range(0, len(file_tokens), 200):
        batch = file_tokens[start:start + 200]
        data = api_post_json(token, "/drive/v1/metas/batch_query",
                             {"request_tokens": batch, "with_url": True},
                             label="drive_metas")
        for meta in (data.get("data") or {}).get("metas") or []:
            url = (meta.get("url") or "").strip()
            if meta.get("token") and url:
                out[meta["token"]] = url
        if start + 200 < len(file_tokens):
            time.sleep(0.15)
    return out


def _backfill_drive_urls(token: str, files: List[Dict[str, Any]]) -> None:
    """@description: 为 url 为空的非 folder 文件批量补访问链接（官方方案，
    见 drive_batch_query_urls）。尽力而为：补链接失败只记日志，
    不影响列表数据本身返回。
    """
    pending = [f.get("token") for f in files
               if f.get("type") != "folder"
               and f.get("token")
               and not (f.get("url") or "").strip()]
    if not pending:
        return
    try:
        url_map = drive_batch_query_urls(token, pending)
    except FeishuRateLimitError:
        logger.warning("drive 元数据补链接触达频控，本次列表不带 url 返回")
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("drive 元数据补链接失败，本次列表不带 url 返回：%s", exc)
        return
    for f in files:
        if f.get("token") in url_map:
            f["url"] = url_map[f["token"]]


def wiki_nodes_for_space(user_id: str, space_id: str,
                         parent_node_token: str | None = None,
                         force: bool = False
                         ) -> Tuple[List[Dict[str, Any]], bool]:
    """@description: 拉某个层级的直属子节点，只使用节点接口
    GET /wiki/v2/spaces/{space_id}/nodes（不再调用易触发用户级频控惩罚的
    /wiki/v2/spaces 空间列表接口）；space_id=my_library 表示「我的文档库」。
    parent_node_token 为空 → 顶层节点（wiki 列表页数据源）；
    不为空 → 该节点的直属一级子节点（前端展开时懒加载，不做全量递归）。
    缓存按 (user, space, parent) 2 分钟隔离：命中完全不调飞书 API；
    force=True（前端点刷新）跳过缓存读取强制回源，拉取后仍回写缓存。
    频控冷却期内直接抛错（不消耗飞书配额，让分钟级窗口得以静默重置）。
    返回 (节点列表, 是否命中缓存)，前端据此展示「缓存/实时」标记。
    """
    cache_sub = (f"{space_id}:{parent_node_token}"
                 if parent_node_token else space_id)
    if not force:
        cached = _cache_get("wiki_nodes", user_id, sub=cache_sub)
        if cached is not None:
            return cached, True

    def _fetch() -> List[Dict[str, Any]]:
        _assert_not_blocked(user_id)
        try:
            token = get_user_token(user_id)
            nodes = _fetch_space_nodes(
                token, space_id,
                "我的文档库" if space_id == "my_library" else None,
                parent_node_token=parent_node_token)
        except FeishuRateLimitError:
            _mark_blocked(user_id)
            raise
        return nodes

    nodes = call_with_rate_limit_wait(user_id, _fetch)
    _cache_set("wiki_nodes", user_id, nodes, sub=cache_sub)
    return nodes, False


def _fetch_space_nodes(token: str, space_id: str, space_name: str | None,
                       parent_node_token: str | None = None
                       ) -> List[Dict[str, Any]]:
    """@description: 拉某层级的直属子节点（自动翻页 + 节流），
    节点附 space_name 标注所属空间。官方文档要点：
    - 节点接口用路径参数形式 GET /wiki/v2/spaces/{space_id}/nodes；
    - parent_node_token 不传返回顶层节点；传入则只返回该节点直属一级子节点
      （不会一次返回全部后代，深层遍历必须逐层懒加载）。
    """
    result: List[Dict[str, Any]] = []
    page_token = ""
    while True:
        params: Dict[str, Any] = {"page_size": 50}
        if parent_node_token:
            params["parent_node_token"] = parent_node_token
        if page_token:
            params["page_token"] = page_token
        data = (api_get(
            token, f"/wiki/v2/spaces/{space_id}/nodes", params=params,
            label=f"wiki_nodes:{space_id}").get("data") or {})
        for node in data.get("items", []):
            node["space_name"] = space_name
            result.append(node)
        page_token = data.get("page_token", "")
        if not page_token:
            break
        time.sleep(0.15)
    return result
