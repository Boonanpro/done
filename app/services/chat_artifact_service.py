"""
chat_artifact のビジネスロジック
"""
from datetime import datetime, timezone
from typing import Optional, List
import re
from pathlib import Path
from urllib.parse import urlsplit
from app.services.artifact_public_assets import ensure_artifact_icons
from app.services.artifact_url_guard import is_legacy_alias_url, public_url_for_slug
from app.services.supabase_client import get_supabase_client

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _app_dirs() -> list[Path]:
    """成果物のページを探すフォルダ（動いているダンの木を先に、このコードの木を後に）。

    2026-12-03: 新しく作った確認ページ nakamura-1203-check が成果物タブの切り替えに出なかった。
    画面が呼ぶ一覧は世代の写し（dan-workspace/releases/<世代>/）で動いていて、その写しには
    写した後に作った成果物のページが無いため「ページが無い」と外していた。成果物は
    動いているダンの木（LIVE_ROOT）に書かれ、画面（/preview/<slug>）もそこから出る。
    """
    from app.paths import LIVE_ROOT

    dirs = [LIVE_ROOT / "frontend" / "src" / "app"]
    own = PROJECT_ROOT / "frontend" / "src" / "app"
    if own not in dirs:
        dirs.append(own)
    return dirs


def _find_app_file(*parts: str) -> Optional[Path]:
    for base in _app_dirs():
        candidate = base / Path(*parts)
        if candidate.exists():
            return candidate
    return None


class ChatArtifactService:
    def __init__(self):
        self.supabase = get_supabase_client().client
        self.table = "chat_artifact"

    def _normalize_payload(self, payload: dict) -> dict:
        slug = (payload.get("slug") or "").strip()
        kind = payload.get("kind") or "production"
        preview_url = payload.get("preview_url")
        if slug:
            payload.setdefault("preview_url", f"/artifacts/{slug}")
            preview_url = payload.get("preview_url")
        artifact_type = payload.get("artifact_type") or self.infer_artifact_type(
            slug=slug,
            label=payload.get("label"),
            path=preview_url,
        )
        payload["kind"] = kind
        payload["artifact_type"] = artifact_type
        if slug:
            default_share_url = self._share_url_for(preview_url, slug)
            payload.setdefault("share_url", default_share_url)
            payload.setdefault("draft_url", default_share_url)
            payload["share_url"] = self._to_preview_url(payload.get("share_url"), slug)
            payload["draft_url"] = self._to_preview_url(payload.get("draft_url"), slug)
        # Registration means that the artifact exists locally.  It does not
        # mean that an external Vercel deployment has already answered.
        payload.setdefault("publish_status", "created")
        payload.setdefault("delivery_status", "created")
        payload.setdefault("delivery_mode", "preview")
        payload.setdefault("target_audience", "internal")
        payload.setdefault("requires_auth", False)
        payload.setdefault("payment_responsibility", "owner_pays")
        payload["delivery_checklist"] = self._merge_public_profile(
            payload.get("delivery_checklist"),
            slug=slug,
            preview_url=payload.get("preview_url"),
            share_url=payload.get("share_url"),
            label=payload.get("label"),
            artifact_type=artifact_type,
            requires_auth=payload.get("requires_auth", False),
        )
        if slug and kind != "demo":
            ensure_artifact_icons(slug, payload.get("label") or slug)
        return payload

    @classmethod
    def _delivery_url_for(cls, slug: str, share_url: str | None = None) -> str:
        """成果物の実在する公開URL。

        専用 Vercel プロジェクトの URL（= share_url）が最優先。まだ公開前なら
        相対パス /preview/<slug> を返す。廃止済みの <slug>-done.vercel.app は
        404 を返すので、ここで作らない・引き継がない。
        """
        candidate = str(share_url or "").strip()
        if candidate.startswith(("http://", "https://")) and not is_legacy_alias_url(candidate):
            return candidate.rstrip("/")
        return public_url_for_slug(slug)

    @staticmethod
    def _delivery_domain_for(public_url: str) -> str:
        if not public_url.startswith(("http://", "https://")):
            return ""
        try:
            return urlsplit(public_url).netloc
        except Exception:
            return ""

    @classmethod
    def _merge_public_profile(
        cls,
        value: dict | None,
        *,
        slug: str,
        preview_url: str | None,
        share_url: str | None,
        label: str | None,
        artifact_type: str,
        requires_auth: bool,
    ) -> dict:
        checklist = value if isinstance(value, dict) else {}
        if not slug:
            return checklist

        public_url = cls._delivery_url_for(slug, share_url)
        profile = {
            **(checklist.get("public_profile") if isinstance(checklist.get("public_profile"), dict) else {}),
            "artifact_slug": slug,
            "public_url": public_url,
            "alias_domain": cls._delivery_domain_for(public_url),
            "title": label or slug.replace("-", " ").replace("_", " "),
            "manifest_path": f"/artifacts/{slug}/manifest.webmanifest",
            "start_url": f"/preview/{slug}",
            "scope": f"/preview/{slug}",
            "auth_policy": "auth_required" if requires_auth else "public",
            "artifact_type": artifact_type,
        }
        recorded_delivery = str(checklist.get("delivery_url") or "").strip()
        if not recorded_delivery or is_legacy_alias_url(recorded_delivery):
            recorded_delivery = public_url
        # share_path は「サイト内のパス」。絶対URLが来たら共有パスに戻す。
        recorded_share_path = str(checklist.get("share_path") or "").strip()
        if not recorded_share_path or is_legacy_alias_url(recorded_share_path):
            candidate = str(share_url or "").strip()
            recorded_share_path = (
                f"/preview/{slug}"
                if not candidate or candidate.startswith(("http://", "https://"))
                else candidate
            )
        return {
            **checklist,
            "public_profile": profile,
            "delivery_url": recorded_delivery,
            "share_path": recorded_share_path,
            "preview_url": checklist.get("preview_url") or preview_url or f"/artifacts/{slug}",
        }

    @staticmethod
    def _to_preview_url(value: str | None, slug: str) -> str:
        if not value:
            return f"/preview/{slug}"
        if value == f"/artifacts/{slug}" or value.startswith(f"/artifacts/{slug}/"):
            return value.replace(f"/artifacts/{slug}", f"/preview/{slug}", 1)
        return value

    @staticmethod
    def _share_url_for(preview_url: str | None, slug: str) -> str:
        value = preview_url or f"/artifacts/{slug}"
        match = re.match(r"^/artifacts/([^/?#]+)([^?#]*)?([?#].*)?$", value)
        if match:
            return f"/preview/{match.group(1)}{match.group(2) or ''}{match.group(3) or ''}"
        return f"/preview/{slug}"

    @staticmethod
    def _local_route_exists(url: str | None) -> bool:
        if not url:
            return False
        path = url.split("?", 1)[0].split("#", 1)[0].strip("/")
        parts = path.split("/")
        if not parts or parts[0] not in {"artifacts", "preview"}:
            return True
        if len(parts) < 2:
            return False
        if parts[0] == "preview":
            parts[0] = "artifacts"
        return _find_app_file(*parts, "page.tsx") is not None

    @staticmethod
    def _read_source_for_inference(path: str | None) -> str:
        if not path:
            return ""
        normalized = path.replace("\\", "/").split("?", 1)[0].split("#", 1)[0]
        candidate: Optional[Path] = None
        if "frontend/src/app/" in normalized:
            rel = normalized.split("frontend/src/app/", 1)[1]
            candidate = _find_app_file(*rel.split("/"))
        elif normalized.startswith("/artifacts/") or normalized.startswith("/preview/"):
            route_parts = normalized.strip("/").split("/")
            if route_parts and route_parts[0] == "preview":
                route_parts[0] = "artifacts"
            candidate = _find_app_file(*route_parts, "page.tsx")
        if not candidate or not candidate.exists() or candidate.suffix not in {".tsx", ".ts", ".jsx", ".js"}:
            return ""
        try:
            return candidate.read_text(encoding="utf-8", errors="ignore")[:80_000]
        except Exception:
            return ""

    @staticmethod
    def _infer_artifact_type_from_source(source: str) -> Optional[str]:
        if not source:
            return None
        text = source.lower()

        website_score = 0
        tool_score = 0
        dashboard_score = 0

        website_markers = (
            "export const metadata",
            "<header",
            "<footer",
            "hero",
            "cta",
            "site-nav",
            "sitefooter",
            "lpshell",
            "landing",
            "company",
            "corporate",
            "contact",
            "services",
            "about",
            "testimonials",
            "pricing",
            "seo",
        )
        tool_markers = (
            "usestate(",
            "usememo(",
            "useeffect(",
            "fetch(",
            "input",
            "textarea",
            "form",
            "button",
            "search",
            "filter",
            "sort",
            "query",
            "results",
            "toggle",
            "submit",
            "download",
            "upload",
            "copytoclipboard",
        )
        dashboard_markers = (
            "dashboard",
            "analytics",
            "kpi",
            "chart",
            "recharts",
            "table",
            "metric",
            "stats",
            "card",
            "trend",
            "calendar",
            "bookings",
            "monitor",
        )

        website_score += sum(2 for marker in website_markers if marker in text)
        tool_score += sum(1 for marker in tool_markers if marker in text)
        dashboard_score += sum(2 for marker in dashboard_markers if marker in text)

        if "export default function" in text:
            tool_score += 1
        if re.search(r"const\s+\[[^\]]+,\s*set[A-Z]", source):
            tool_score += 3
        if re.search(r"\.(map|filter|sort)\(", text):
            tool_score += 2
        if re.search(r"<(form|input|textarea|select)\b", text):
            tool_score += 3
        if re.search(r"<(main|section|header|footer)\b", text) and "export const metadata" in text:
            website_score += 5
        if "sr-only" in text and ("h1" in text or "<h1" in text):
            website_score += 1

        # A dashboard is also a tool, but the UI needs a separate handoff policy.
        if dashboard_score >= 5 and dashboard_score >= website_score:
            return "dashboard"
        if website_score >= 8 and website_score >= tool_score + 2:
            return "website"
        if tool_score >= 5:
            return "tool"
        if website_score >= 5:
            return "website"
        return None

    @staticmethod
    def infer_artifact_type(slug: str = "", label: str | None = None, path: str | None = None) -> str:
        normalized_path = (path or "").replace("\\", "/").lower()
        path_parts = [part for part in normalized_path.split("/") if part]
        if "dashboards" in path_parts or "dashboard" in path_parts:
            return "dashboard"
        if any(part in path_parts for part in ("sites", "websites", "landing-pages")):
            return "website"
        if "tools" in path_parts:
            return "tool"

        text = " ".join([slug or "", label or "", path or ""]).lower()
        if any(token in text for token in ("dashboard", "dash", "analytics", "kpi")):
            return "dashboard"

        source_type = ChatArtifactService._infer_artifact_type_from_source(
            ChatArtifactService._read_source_for_inference(path)
        )
        if source_type:
            return source_type

        if any(token in text for token in ("website", "site", "homepage", "hp", "lp", "landing", "corporate", "company")):
            return "website"
        return "tool"

    async def list(
        self,
        user_id: str,
        project_id: Optional[str] = None,
        room_id: Optional[str] = None,
        limit: int = 100,
    ) -> List[dict]:
        query = (
            self.supabase.table(self.table)
            .select("*")
            .eq("created_by", user_id)
        )
        if room_id:
            query = query.eq("room_id", room_id)
        elif project_id:
            query = query.eq("project_id", project_id)
        result = query.order("created_at", desc=True).limit(limit).execute()
        rows = [
            row for row in (result.data or [])
            if self._local_route_exists(row.get("preview_url"))
        ]
        return self._attach_delivery_urls(rows)

    async def get(self, artifact_id: str, user_id: str) -> Optional[dict]:
        result = (
            self.supabase.table(self.table)
            .select("*")
            .eq("id", artifact_id)
            .eq("created_by", user_id)
            .execute()
        )
        rows = self._attach_delivery_urls(result.data or [])
        return rows[0] if rows else None

    def _attach_delivery_urls(self, artifacts: List[dict]) -> List[dict]:
        """Add each artifact's actual release URL without altering its card.

        Older cards still contain the former /preview/<slug> route.  The
        durable publication ledger is the only record that can tell us whether
        a dedicated Vercel release exists, so API readers receive that URL as
        ``delivery_url``.  This makes old and new artifacts follow the same
        source of truth without a risky bulk rewrite of user records.
        """
        if not artifacts:
            return artifacts

        ids = [str(row.get("id")) for row in artifacts if row.get("id")]
        if not ids:
            return artifacts
        try:
            result = (
                self.supabase.table("artifact_publication")
                .select("artifact_id,shared_url,release_number,published_at,status,job_status")
                .in_("artifact_id", ids)
                .not_.is_("shared_url", "null")
                .order("release_number", desc=True)
                .execute()
            )
        except Exception:
            # The artifact card remains usable while a deployment record is
            # unavailable (for example during a migration rollout).
            return artifacts

        latest_urls: dict[str, str] = {}
        latest_release: dict[str, dict] = {}
        for release in result.data or []:
            artifact_id = str(release.get("artifact_id") or "")
            shared_url = str(release.get("shared_url") or "").strip()
            if artifact_id and shared_url.startswith(("https://", "http://")):
                latest_urls.setdefault(artifact_id, shared_url.rstrip("/"))
                latest_release.setdefault(artifact_id, release)

        # Whether the published copy was built from the current files
        # (current / updating / stale / none).  The 成果物 tab shows the files
        # themselves and uses this only to label the published copy.
        from app.services.artifact_freshness import release_state

        out = []
        for row in artifacts:
            artifact_id = str(row.get("id"))
            try:
                state = release_state(str(row.get("slug") or ""), latest_release.get(artifact_id))
            except Exception:  # noqa: BLE001 - a label must never break the artifact list
                state = None
            out.append({**row, "delivery_url": latest_urls.get(artifact_id), "release_state": state})
        return out

    def create_sync(self, data: dict, user_id: str) -> Optional[dict]:
        payload = self._normalize_payload({**data, "created_by": user_id})
        if payload.get("project_id"):
            payload["project_id"] = str(payload["project_id"])
        if payload.get("room_id"):
            payload["room_id"] = str(payload["room_id"])
        if payload.get("message_id"):
            payload["message_id"] = str(payload["message_id"])
        result = self.supabase.table(self.table).insert(payload).execute()
        artifact = result.data[0] if result.data else None

        # Keep delivery history separately from the artifact card.  This is
        # best-effort during the migration so a missing migration can never
        # prevent a user from receiving their newly created artifact.
        if artifact:
            try:
                from app.services.artifact_publication_service import ArtifactPublicationService
                ArtifactPublicationService().ensure_draft_release(artifact["id"])
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "publication ledger initialization failed for artifact %s", artifact.get("id")
                )

        # dan-notion 自動整理: project 配下に block を追加
        # 失敗しても artifact 作成自体は成功扱いにする（best-effort）
        # dan-notion 自動整理: project_id 有無に関係なく inbox に投入し AI 後段仕分けに委ねる
        if artifact:
            try:
                from app.services.dan_notion_service import get_dan_notion_service
                project_title = None
                pid = artifact.get("project_id")
                if pid:
                    project_row = (
                        self.supabase.table("projects")
                        .select("title")
                        .eq("id", pid)
                        .limit(1)
                        .execute()
                    )
                    project_title = project_row.data[0]["title"] if project_row.data else None
                get_dan_notion_service().add_artifact_block_to_project(
                    user_id=user_id,
                    project_id=pid,
                    project_title=project_title,
                    artifact=artifact,
                )
            except Exception:
                import logging
                logging.getLogger(__name__).exception(
                    "dan-notion sync failed for artifact %s", artifact.get("id")
                )

        return artifact

    async def create(self, data: dict, user_id: str) -> Optional[dict]:
        return self.create_sync(data, user_id)

    async def update(self, artifact_id: str, data: dict, user_id: str) -> Optional[dict]:
        data = self._normalize_payload(data) if data.get("slug") else data
        result = (
            self.supabase.table(self.table)
            .update(data)
            .eq("id", artifact_id)
            .eq("created_by", user_id)
            .execute()
        )
        return result.data[0] if result.data else None

    async def mark_preview_live(self, artifact_id: str, user_id: str) -> Optional[dict]:
        artifact = await self.get(artifact_id, user_id)
        if not artifact:
            return None
        slug = artifact["slug"]
        return await self.update(
            artifact_id,
            {
                "share_url": artifact.get("share_url") or f"/preview/{slug}",
                "draft_url": artifact.get("draft_url") or f"/preview/{slug}",
                "publish_status": "preview_live",
                "last_publish_error": None,
            },
            user_id,
        )

    async def connect_domain(self, artifact_id: str, domain: str, user_id: str) -> Optional[dict]:
        artifact = await self.get(artifact_id, user_id)
        if not artifact:
            return None
        if artifact.get("artifact_type") != "website":
            raise ValueError("custom domains are only available for website artifacts")
        normalized = domain.strip().lower().replace("https://", "").replace("http://", "").split("/")[0]
        if "." not in normalized:
            raise ValueError("domain must be a fully qualified domain name")
        return await self.update(
            artifact_id,
            {
                "custom_domain": normalized,
                "production_url": f"https://{normalized}",
                "publish_status": "domain_pending",
                "last_publish_error": None,
                "published_at": datetime.now(timezone.utc).isoformat(),
            },
            user_id,
        )

    async def list_custom_domain_map(self) -> dict:
        """custom_domain が設定された全 artifact の host -> slug マップ。

        middleware がカスタムドメインのリクエストを正しい artifact に
        ルーティングするために使う (公開・認証なし)。
        """
        result = (
            self.supabase.table(self.table)
            .select("slug, custom_domain")
            .execute()
        )
        mapping: dict = {}
        for row in result.data or []:
            domain = (row.get("custom_domain") or "").strip().lower()
            slug = row.get("slug")
            if not domain or not slug:
                continue
            mapping[domain] = slug
            if not domain.startswith("www."):
                mapping[f"www.{domain}"] = slug
        return mapping

    async def get_site_meta_by_host(self, host: str) -> Optional[dict]:
        """独自ドメイン(host)からSEO構造化データ用の最小メタを返す（公開・認証なし）。

        全成果物が独自ドメインを取得した時、共通レイアウトが host からこの情報を引いて
        JSON-LD(WebSite/Organization) を自動で埋め込めるようにするための土台。
        住所/電話などの NAP は構造化保持していないので name/url/type のみ返す。
        """
        h = (host or "").strip().lower()
        if h.startswith("www."):
            h = h[4:]
        if not h:
            return None
        try:
            result = (
                self.supabase.table(self.table)
                .select("slug, label, custom_domain")
                .in_("custom_domain", [h, f"www.{h}"])
                .limit(1)
                .execute()
            )
        except Exception:  # noqa: BLE001
            return None
        if not result.data:
            return None
        row = result.data[0]
        slug = row.get("slug") or ""
        label = row.get("label") or slug.replace("-", " ").replace("_", " ").strip()
        atype = self.infer_artifact_type(slug, row.get("label"))
        return {"slug": slug, "name": label or h, "type": atype, "url": f"https://{h}"}

    async def get_by_domain_setup_token(self, token: str) -> Optional[dict]:
        """ドメイン案内フローのトークンで artifact を引く (公開ページ用・認証なし)。"""
        if not token:
            return None
        result = (
            self.supabase.table(self.table)
            .select("*")
            .eq("domain_setup_token", token)
            .limit(1)
            .execute()
        )
        return result.data[0] if result.data else None

    async def delete(self, artifact_id: str, user_id: str) -> bool:
        result = (
            self.supabase.table(self.table)
            .delete()
            .eq("id", artifact_id)
            .eq("created_by", user_id)
            .execute()
        )
        return bool(result.data)
