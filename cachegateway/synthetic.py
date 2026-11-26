"""本地合成目录与合成源站。

两个地址：
- /catalog/guide-1        文件说明，按 language 返回 zh/en 两种表示，
                          detail 工作台还会带 layout=detail；
- /availability/guide-1   另一个地址，查询该条目的可演练状态。

源站按“变体”独立发布、独立回答条件验证；重连时可以分批把各变体结果送回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .model import norm_headers, norm_vary, select_from_headers, variant_token


@dataclass
class OriginRepresentation:
    select: dict[str, Optional[str]]
    vary: list[str]
    etag: str
    body: Any
    versions: dict[str, int]
    ttl: int = 10
    shared: bool = True

    def matches_headers(self, headers: dict[str, str]) -> bool:
        return all(headers.get(k) == v for k, v in self.select.items())


class SyntheticCatalog:
    """编辑方维护的合成回放目录内容。"""

    GUIDE = "guide-1"

    @staticmethod
    def initial_docs() -> dict[str, OriginRepresentation]:
        return {
            "zh_summary": OriginRepresentation(
                select={"language": "zh"},
                vary=["language"],
                etag='W/"guide-zh-v1"',
                body="《本地回放演练指南》旧版说明（中文）",
                versions={"entry": 1, "file": 3},
                ttl=10,
            ),
            "en_summary": OriginRepresentation(
                select={"language": "en"},
                vary=["language"],
                etag='W/"guide-en-v1"',
                body="Replay drill guide: old English description",
                versions={"entry": 1, "file": 3},
                ttl=10,
            ),
            "availability": OriginRepresentation(
                select={},
                vary=[],
                etag='"avail-v1"',
                body={"entry": "guide-1", "available": True, "slots": ["zh", "en"]},
                versions={"entry": 1, "availability": 1},
                ttl=10,
            ),
        }

    @staticmethod
    def uris() -> dict[str, str]:
        return {
            "doc": f"/catalog/{SyntheticCatalog.GUIDE}",
            "availability": f"/availability/{SyntheticCatalog.GUIDE}",
        }


class SyntheticOrigin:
    """持有“源站当前已发布”的表示；按 ticket 上下文给出 200/304。"""

    def __init__(self) -> None:
        self.uris = SyntheticCatalog.uris()
        self.representations: dict[str, list[OriginRepresentation]] = {
            self.uris["doc"]: [
                SyntheticCatalog.initial_docs()["zh_summary"],
                SyntheticCatalog.initial_docs()["en_summary"],
            ],
            self.uris["availability"]: [
                SyntheticCatalog.initial_docs()["availability"],
            ],
        }
        self.log: list[dict[str, Any]] = []

    # -- 编辑发布：只更新被点名的变体，模拟分批/分语言落地 ------------------

    def publish_doc_update(
        self,
        *,
        language: str,
        etag: str,
        body: str,
        versions: dict[str, int],
        layout: Optional[str] = None,
        vary: Optional[list[str]] = None,
        ttl: int = 10,
    ) -> None:
        uri = self.uris["doc"]
        select = {"language": language}
        if layout is not None:
            select["layout"] = layout
        use_vary = norm_vary(vary or (["language", "layout"] if layout is not None else ["language"]))
        rep = OriginRepresentation(
            select={k: select.get(k) for k in use_vary},
            vary=use_vary,
            etag=etag,
            body=body,
            versions=dict(versions),
            ttl=ttl,
        )
        # 同变体替换源站当前表示
        for i, old in enumerate(self.representations[uri]):
            if variant_token(old.select) == variant_token(rep.select):
                self.representations[uri][i] = rep
                return
        self.representations[uri].append(rep)

    def publish_availability_update(
        self, *, etag: str, body: Any, versions: dict[str, int]
    ) -> None:
        uri = self.uris["availability"]
        self.representations[uri] = [
            OriginRepresentation(select={}, vary=[], etag=etag, body=body, versions=dict(versions))
        ]

    # -- 匹配与回答 ---------------------------------------------------------

    def match(self, uri: str, headers: dict[str, str]) -> Optional[OriginRepresentation]:
        headers = norm_headers(headers)
        best: Optional[OriginRepresentation] = None
        best_score = -1
        for rep in self.representations.get(uri, []):
            if rep.matches_headers(headers):
                score = len(rep.vary)
                if score > best_score:
                    best, best_score = rep, score
        return best

    def answer(
        self,
        *,
        ticket: str,
        uri: str,
        headers: dict[str, str],
        sent_etag: Optional[str],
        sent_basis: Optional[dict[str, int]] = None,
        at: int = 0,
    ) -> dict[str, Any]:
        """生成与 examples 同构的 origin record。

        条件标记命中“该请求实际选中的源站表示”才 304；否则 200 新正文。
        注意：弱 etag 跨语言复用时，匹配仍然先按 headers 选变体。
        """
        rep = self.match(uri, headers)
        if rep is None:
            # 合成源兜底：按请求即时构造一个默认表示，保证演练可继续。
            rep = OriginRepresentation(
                select={k: headers.get(k) for k in ("language",) if headers.get(k)},
                vary=["language"],
                etag=f'"auto-{ticket}"',
                body=f"合成源即时正文 ticket={ticket}",
                versions={"entry": 1},
            )
            self.representations.setdefault(uri, []).append(rep)

        if sent_etag is not None and sent_etag == rep.etag:
            record = {
                "ticket": ticket,
                "status": 304,
                "etag": rep.etag,
                "versions": dict(sent_basis or rep.versions),
            }
        else:
            record = {
                "ticket": ticket,
                "status": 200,
                "etag": rep.etag,
                "body": rep.body,
                "vary": list(rep.vary),
                "versions": dict(rep.versions),
                "ttl": rep.ttl,
                "shared": rep.shared,
            }
        self.log.append({"at": at, **record})
        return record
