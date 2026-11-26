"""端到端合成演练：目录两个地址、双语变体、成组编辑、分批源站、重启、值班员选择。"""

from __future__ import annotations

from pathlib import Path

from .synthetic import SyntheticCatalog
from .workbench import LocalWorkbench


def run_demo(state_dir: str | Path) -> None:
    bench = LocalWorkbench(state_dir, echo=True)
    uris = SyntheticCatalog.uris()
    doc, avail = uris["doc"], uris["availability"]

    def banner(text: str) -> None:
        print("\n" + "=" * 78)
        print(text)
        print("=" * 78)

    banner("① 工作台打开中文/英文说明与另一地址的可用性（冷缓存 → 全量取）")
    bench.request("zh-init", doc, {"language": "zh"}, at=0)
    bench.request("en-init", doc, {"language": "en"}, at=0)
    bench.request("avail-init", avail, {}, at=1)
    bench.retry("zh-init", at=1)
    bench.retry("en-init", at=1)
    bench.retry("avail-init", at=2)

    banner("② 共享新鲜期内：再次请求直接命中；客户带 etag → 网关直接 304 确认")
    bench.request("zh-again", doc, {"language": "zh"}, at=3)
    en_etag = 'W/"guide-en-v1"'
    bench.request("en-conditional", doc, {"language": "en"},
                  if_none_match=en_etag, at=3)
    bench.request("avail-again", avail, {}, at=4)

    banner("③ TTL 过期但编辑尚未发布：strict 请求建议带精确 etag+basis 条件重验证")
    bench.request("slow-zh", doc, {"language": "zh"}, at=13)
    # 按建议开票（conditional），源站响应稍后因“重连慢”迟到
    brief = bench.gw._pending_brief(bench.gw.state.requests["slow-zh"])  # noqa: SLF001
    sug = brief["suggested_validate"]
    old_ticket = "old-zh-304"
    bench.send("validate", {
        "id": "slow-zh", "ticket": old_ticket,
        "etag": sug["etag"], "basis": sug["basis"],
    }, at=13)

    banner("④ 编辑方发布成组变更 catalog-2，floors entry=2/file=4/availability=2")
    bench.edit("catalog-2", {"entry": 2, "file": 4, "availability": 2}, at=14)

    # 源站只发布了中文说明与可用性的 v2；英文说明尚未发布（分批/分语言）
    bench.origin.publish_doc_update(
        language="zh", etag='"guide-zh-v2"',
        body="《本地回放演练指南》v2 中文说明",
        versions={"entry": 2, "file": 4},
    )
    bench.origin.publish_availability_update(
        etag='"avail-v2"',
        body={"entry": "guide-1", "available": True, "slots": ["zh", "en"], "catalog": 2},
        versions={"entry": 2, "availability": 2},
    )
    # 英文详情变体已在源站就绪：vary 扩展为 language+layout
    bench.origin.publish_doc_update(
        language="en", layout="detail", etag='"guide-en-detail-v2"',
        body="Drill Guide v2 — Details (EN, layout=detail)",
        versions={"entry": 2, "file": 4},
        vary=["language", "layout"],
    )

    banner("⑤ 编辑后：strict-zh 不被低下限在途票盖章；reader 明确选择 allow_stale 读旧")
    bench.request("strict-zh", doc, {"language": "zh"}, at=15)
    bench.request("reader-zh", doc, {"language": "zh"}, allow_stale=True, at=15)
    bench.request("strict-en", doc, {"language": "en"}, at=15)
    bench.request("detail-en", doc, {"language": "en", "layout": "detail"}, at=15)

    banner("⑥ 旧票的迟到 304 只确认旧表示：不能宣布 catalog-2 已一致")
    bench.deliver_scripted_origin({
        "ticket": old_ticket, "status": 304,
        "etag": 'W/"guide-zh-v1"', "versions": {"entry": 1, "file": 3},
    }, at=16)

    banner("⑦ 网关重启：从磁盘恢复正文来源、等待请求与未兑现编辑部分")
    bench.restart(at=17)
    print("\n-- 重启后立即核对 /catalog/guide-1 的正文来自哪个变体/版本/boot --")
    bench.inspect({"uri": doc}, at=17)
    bench.inspect({"edit": "catalog-2"}, at=17)

    banner("⑧ 值班员观察后选择 retry：中文/可用性/英文详情分别取回 v2 证明")
    bench.retry("strict-zh", at=18)   # 自动合并 slow-zh
    # availability 初次响应早已完成；编辑后用一个新的 strict 请求触发刷新
    bench.request("avail-v2-req", avail, {}, at=18)
    bench.retry("avail-v2-req", at=18)
    bench.retry("detail-en", at=19)

    banner("⑨ 检查变更兑现：只剩英文“普通说明”变体未刷新；详情变体不能替它盖章")
    bench.inspect({"edit": "catalog-2"}, at=19)

    banner("⑩ 值班员先允许英文调用方读旧（显式版本与落后原因），再重试英文普通变体")
    bench.request("reader-en-old", doc, {"language": "en"}, allow_stale=True, at=20)
    bench.retry("strict-en", at=20)
    bench.inspect({"id": "strict-en"}, at=20)

    banner("⑪ 源站重连第二批：英文普通变体 v2 回来，再次 retry 后整组兑现")
    bench.origin.publish_doc_update(
        language="en", etag='"guide-en-v2"',
        body="Replay drill guide v2 English description",
        versions={"entry": 2, "file": 4},
    )
    bench.retry("strict-en", at=21)
    bench.inspect({"edit": "catalog-2"}, at=21)

    banner("⑫ 检查 /catalog/guide-1：每个正文来自哪个变体/版本/ticket/boot")
    bench.inspect({"uri": doc}, at=22)
    bench.inspect({}, at=22)

    print("\n演示结束。状态目录：", bench.store.dir)
    print("可用 `python -m cachegateway inspect --state-dir", str(bench.store.dir), "--all` 离线核对。")
