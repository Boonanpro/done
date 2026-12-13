"""Short, bounded actions on the authenticated standalone call screen.
Client focus is evidence of visibility, never a write request. All edits start from a spoken turn.
"""

import asyncio
import json
import math
import re
import time
import unicodedata
import uuid
from copy import deepcopy

from app.services import call_tables as tables
from app.services import timeline_draft as td
from app.services import timeline_live as tl
from app.services.timeline_revs import rev_of
from app.services.call_tables import Changed

NUM = r"(\d+)(?:番目?|行目|つ目|個目)"
WHEN = r"(?:(\d+)分)?(\d+(?:\.\d+)?)秒"
UNSENT = r"(?:まだ)?(?:送ってい?ない|未送信|連絡してい?ない|未連絡)"
EDIT = r"(.{1,250}?)に(?:直して|変えて|変更して|して|書き換えて)"
LABEL = {
    "日時": "確定日時",
    "面談日時": "確定日時",
    "名前": "お名前",
    "金額": "提案価格（税込）",
    "価格": "提案価格（税込）",
    "値段": "提案価格（税込）",
    "リンク": "参加リンク",
}


def norm(s):
    return unicodedata.normalize("NFKC", s).strip()


def focus(stage, body):
    view = getattr(stage, "direct", None)
    if not view or body.get("session_id") != stage.session_id or view["rev"] != body.get("rev"):
        return {"accepted": False}
    if body.get("index", 0) <= view.get("index", 0):
        return {"accepted": False}
    # Only trust the saved project in this room. A hand edit can change clip
    # numbering, so retire the previous focus before accepting another command.
    previous = view
    if view["kind"] == "video" and body.get("visible", True):
        if body.get("content_id") != view["id"]:
            view.update(visible=False, index=body["index"])
            return {"accepted": False}
        if body.get("editor_rev") != view["editor_rev"]:
            view.update(visible=False, index=body["index"])
            content, seq = tl.live_sequence(stage.room_id, view["id"])
            if not seq or rev_of(seq) != body.get("editor_rev"):
                return {"accepted": False}
            view = video(stage.room_id, content)
    key = body.get("selected", "")
    if key and not any(r["id"] == key for r in view["rows"]):
        if view["kind"] == "video":
            view.update(index=body["index"], visible=False)
        return {"accepted": False}
    at = body.get("at", 0)
    if not math.isfinite(at) or not 0 <= at <= view.get("duration", 0) + 0.1:
        return {"accepted": False}
    view.update(
        index=body["index"],
        selected=key,
        at=at,
        playing=body.get("playing", False),
        visible=body.get("visible", True),
        seen=time.monotonic(),
    )
    _ack_next_video(stage, view)
    if view is not previous:
        view.update(rev=uuid.uuid4().hex, index=0, visible=False)
        stage._apply(view["title"], direct=view)
    return {"accepted": True}


def video(room, content):
    seq = td._content_sequence(content)
    rows = []
    for track in seq["tracks"]:
        for c in track.get("clips", []):
            aid = c.get("asset_id")
            if track["type"] == "audio" or not (aid or c.get("text")):
                continue
            rows.append(
                {
                    "id": c["id"],
                    "start": c["timeline_start"],
                    "end": c["timeline_end"],
                    "caption": c.get("text") is not None,
                    "label": c.get("text") or c.get("label") or "映像",
                }
            )
    rows.sort(key=lambda r: (r["start"], r["caption"]))

    return {
        "kind": "video",
        "id": content["id"],
        "title": content["title"],
        "rows": rows,
        "editor_rev": rev_of(seq),
        "hash": td.sequence_hash(seq),
        "duration": seq["duration"],
        "at": 0,
        "playing": False,
        "updated": content.get("updated_at"),
    }


def videos(room):
    return [
        c
        for c in td._read_contents_raw(room)
        if (td._content_sequence(c) or {}).get("duration", 0) > 0
        and not c.get("archived")
        and any(t.get("clips") and t["type"] == "video" for t in td._content_sequence(c)["tracks"])
    ]


def next_video_path(room):
    from app.services.voice_stage import stage_file

    return stage_file(room).with_suffix(".next-video.json")


def open_next_video(stage):
    """One explicit, room-local handoff after a call ended. No old transcript or playback."""
    from app.services.voice_stage import for_room

    if not (getattr(stage, "direct_allowed", False) and stage.user_id
            and getattr(stage.dialogue, "standalone_call", False)
            and for_room(stage.room_id) is stage and not stage.direct and not stage._live()):
        return
    path = next_video_path(stage.room_id)
    try:
        request = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return
    if not isinstance(request, dict) or request.get("room") != stage.room_id:
        return
    content = next((c for c in videos(stage.room_id) if c["id"] == request.get("content")), None)
    if not content:
        return
    view = video(stage.room_id, content)
    view.update(rev=uuid.uuid4().hex, visible=False, index=0)
    stage._apply(view["title"], direct=view)
    stage.next_video_request = (request, view["id"])


def _ack_next_video(stage, view):
    """Consume only once the client confirms this work really loaded in the foreground."""
    pending = getattr(stage, "next_video_request", None)
    if not pending or not view.get("visible") or view.get("id") != pending[1]:
        return
    path = next_video_path(stage.room_id)
    try:
        if json.loads(path.read_text(encoding="utf-8")) == pending[0]:
            path.replace(path.with_suffix(".shown"))
        stage.next_video_request = None
    except (ValueError, OSError):
        stage.next_video_request = None


def visible(view):
    return view.get("visible") and time.monotonic() - view.get("seen", 0) < 6


def selected(view, number=None):
    if not visible(view):
        raise Changed("今の表示を確認できません。資料を開き直してください。")
    if number and 1 <= int(number) <= len(view["rows"]):
        return view["rows"][int(number) - 1]
    if not number:
        for row in view["rows"]:
            if row["id"] == view.get("selected"):
                return row
    raise Changed("画面の番号で指定してください。")


def clock(minutes, seconds):
    return int(minutes or 0) * 60 + float(seconds)


def summary(v):
    if v["kind"] == "video":
        current = [r for r in v["rows"] if r["start"] <= v["at"] < r["end"]]
        detail = "、".join(f"{v['rows'].index(r) + 1}番 {r['label']}" for r in current[:4])
        return f"{v['title']}、全{v['duration']:.1f}秒。{v['at']:.1f}秒。{detail}"
    rows = v["rows"]
    if v.get("selected"):
        rows = [r for r in rows if r["id"] == v["selected"]]

    def line(r):
        values = [
            ("リンクあり" if x else "リンクなし") if k == "参加リンク" else x
            for k, x in zip(v["columns"], r["cells"])
        ]
        return str(v["rows"].index(r) + 1) + "番 " + " ".join(values)

    return f"{v['title']}、{v.get('filter', '')} {len(rows)}件。" + "、".join(map(line, rows[:6]))[:230]


def order(value):
    value = norm(value).replace(",", "")
    if value.isdigit():
        return 0, int(value)
    return 1, tuple(int(s) if s.isdigit() else s for s in re.split(r"(\d+)", value))


def change_table(view, source, words):
    cols = view["columns"]

    def col(name):
        name = LABEL.get(name, name)
        if name not in cols:
            raise Changed("列名を指定してください。")
        return cols.index(name)

    m = re.fullmatch(
        r"(.{1,14}?)(?:の|で|を|が)?(高い順|安い順|早い順|遅い順|新しい順|古い順|昇順|降順|順)(?:に|で)?(?:並べ替えて|並べて|にして|して|見せて)?",
        words,
    )
    if m:
        j = col(m[1])
        view["rows"].sort(
            key=lambda r: order(r["cells"][j]), reverse=m[2] in ("高い順", "遅い順", "新しい順", "降順")
        )
        view["rows"].sort(key=lambda r: not r["cells"][j])
        view["sort"] = m[1] + m[2]
        return view
    m = re.fullmatch(
        r"(?:「?([^「」]{1,35}?)」?)(?:さん)?(?:の行|だけ)?(?:を|で)(?:探して|絞って|検索して|見せて|選んで)",
        words,
    )
    if m:
        if re.search(
            r"送信案|メッセージ|メール|LINE|動画|台本|画像|サイト|資料|ブラウザ|作業|仕事", m[1], re.I
        ):
            return None
        view["rows"] = [
            r for r in view["rows"] if any(m[1].casefold() in norm(x).casefold() for x in r["cells"])
        ]
        view["filter"] = m[1]
        view["selected"] = view["rows"][0]["id"] if len(view["rows"]) == 1 else ""
        return view
    m = re.fullmatch(r"(?:(?:" + NUM + r"|そこ|この行|その行)の)?(.{1,14}?)を" + EDIT, words)
    if m:
        if LABEL.get(m[2], m[2]) not in cols:
            return None
        row = selected(view, m[1])
        field = cols[col(m[2])]
        value = m[3].strip("「」")
        if "価格" in field:
            value = value.replace(",", "").removesuffix("円")
            if re.fullmatch(r"\d+万", value):
                value = str(int(value[:-1]) * 10000)
        if field == "確定日時":
            value = re.sub(
                r"(\d+)月(\d+)日\s*(\d+)時(?:(\d+)分)?",
                lambda x: f"{x[1]}/{x[2]} {int(x[3]):02}:{int(x[4] or 0):02}",
                value,
            )
        if field in source.get("shared", []):
            view["selected"] = row["id"]
            view["pending"] = {
                "key": row["id"],
                "field": field,
                "value": value,
                "message": f"{row['cells'][0]}さんの{field}を「{row['cells'][col(field)]}」から「{value}」に変更します。共有表にも反映されます。",
            }
            return view
        key = row["id"]
    elif words in ("この内容で保存して", "この変更を保存して") and view.get("pending"):
        pending = view.pop("pending")
        key, field, value = pending["key"], pending["field"], pending["value"]
        if selected(view)["id"] != key:
            raise Changed("選択が変わりました。もう一度指定してください。")
    else:
        return None
    new = tables.save(source, view, key, field, value)
    saved = next(r for r in new["rows"] if r["id"] == key)
    view["rows"] = [saved if r["id"] == key else r for r in view["rows"]]
    view.update(selected=key, hash=new["hash"], notice=field + "を保存しました")
    return view


def change_video(view, room, words):
    if words in (
        "一時停止",
        "一時停止して",
        "動画を止めて",
        "再生して",
        "そこから再生して",
        "続きから再生して",
    ):
        view["playing"] = "再生" in words
        return view
    m = re.fullmatch(
        r"(?:動画を)?"
        + WHEN
        + r"(?:から|まで|に|へ)(再生(?:して)?|流して|見せて|飛んで|移動して|戻して|進めて)?",
        words,
    )
    if m:
        at = clock(m[1], m[2])
        if at >= view["duration"]:
            raise Changed("動画の長さを超えています。")
        view.update(at=at, playing=m[3] in ("再生", "再生して", "流して", "見せて"), selected="")
        return view
    m = re.fullmatch(
        r"(?:(?:" + NUM + r"|そこ|このクリップ|そのクリップ)の)?(?:字幕|テロップ)を" + EDIT, words
    )
    cut = re.fullmatch(
        r"(?:(?:"
        + NUM
        + r"|その|この)?(?:の)?クリップを)?(?:"
        + WHEN
        + r"|ここ|そこ)で(?:切って|分割して|カットして)",
        words,
    )
    if not (m or cut):
        return None
    if not visible(view):
        raise Changed("動画を画面に出してから指定してください。")
    at = clock(cut[2], cut[3]) if cut and cut[3] else view["at"]
    idx = (m or cut)[1]
    if idx or view.get("selected"):
        row = selected(view, idx)
    else:
        candidates = [r for r in view["rows"] if r["start"] <= at < r["end"] and r["caption"] == bool(m)]
        if len(candidates) != 1:
            raise Changed("どのクリップか、番号で指定してください。")
        row = candidates[0]
    if row["caption"] != bool(m):
        raise Changed("字幕の番号を指定してください。" if m else "映像の番号を指定してください。")
    if cut and not row["start"] < at < row["end"]:
        raise Changed("選んだ映像の範囲内で指定してください。")
    op, args = ("set_clip", {"text": m[2].strip("「」")}) if m else ("split_clip", {"at": at})
    result = tl.apply_edit(room, view["id"], op, dict(clip_id=row["id"], **args), expected_hash=view["hash"])
    if not result.get("committed"):
        raise Changed("保存できませんでした。動画を開き直してください。")
    content, seq = tl.live_sequence(room, view["id"])
    if not seq or td.sequence_hash(seq) != result["sequence_hash"]:
        raise Changed("保存後に別の変更がありました。開き直してください。")
    revised = video(room, content)
    revised.update(
        at=row["start"] if m else at,
        selected=row["id"] if m else "",
        notice="字幕を保存しました" if m else "映像を分割して保存しました",
    )
    return revised


def _editor_request(room, old, words, context):
    """Resolve a request to display a saved timeline only. Never infer an edit."""
    text = re.sub(r"\s+", "", norm(words))
    action = r"(?:出して|出せ|開いて|見せて|表示して)"
    target = r"(?:エディター?|タイムライン|動画の編集画面)"
    call_screen = r"通話(?:の)?(?:この)?画面に"
    if not (re.search(target + rf"(?:[をにで、]|{call_screen}|ここに){{0,5}}" + action, text)
            or (re.search(call_screen + action, text) and re.search(target, context))):
        return
    if re.search(
        r"出さない|出すな|開かない|しないで|やめて|取り消|切って|切れ|送信|送って|公開して|投稿して|保存して|削除して"
        r"|出してほしくない|出していい|開いていい|(?:PC|パソコン)(?:の方)?(?:に|で)(?:出|開)|(?:コード|画像|テキスト)エディタ",
        text, re.I,
    ):
        return
    works = videos(room)
    if not works:
        return

    def normalize(value):
        return re.sub(r"[の\s、]", "", re.sub(
            r"[一二三四五六七八九](?=本目)",
            lambda m: str("〇一二三四五六七八九".index(m[0])), norm(value)))

    current = normalize(text)
    recent = normalize(context)
    titles = [(c, normalize(c["title"])) for c in works]
    # An ordinal in this request wins over earlier planning (e.g. discussing 3 and 4).
    explicit = re.findall(r"\d+本目", current)
    numbers = explicit or re.findall(r"\d+本目", recent)
    priority = re.search(r"(?:先に|まず|特に).{0,12}?(\d+本目)", current)
    if len(set(explicit)) > 1 and not priority:
        choices = [c for c, t in titles if any(re.search(r"(?<!\d)" + n, t) for n in numbers)]
        if len(choices) > 1:
            return {"kind": "choices", "title": "動画の一覧",
                    "rows": [{"id": c["id"], "label": c["title"]} for c in choices]}
    if numbers:
        number = priority[1] if priority else numbers[-1]
        candidates = [(c, t) for c, t in titles if re.search(r"(?<!\d)" + number, t)]
        if not candidates:
            return
        works = [c for c, _ in candidates]
        for source in (current, recent):
            named = [c for c, t in candidates if (prefix := t.split(number)[0]) and prefix in source]
            if named:
                works = named
                break
    elif old and old["kind"] == "video" and visible(old):
        works = [c for c in works if c["id"] == old["id"]]
    else:
        for source in (current, recent):
            named = [c for c, t in titles if any(len(p) >= 3 and p in source for p in t.split("|"))]
            if named:
                works = named
                break
    if len(works) == 1:
        if old and old["kind"] == "video" and old["id"] == works[0]["id"]:
            return dict(old, playing=False)
        return video(room, works[0])
    if works:
        return {"kind": "choices", "title": "動画の一覧",
                "rows": [{"id": c["id"], "label": c["title"]} for c in works]}


def operate(room, old, words, context):
    # The request can span transcript boundaries and include filler or a trailing question.
    editor = _editor_request(room, old, words, context)
    if editor:
        return editor
    text = (
        re.sub(r"^(?:(?:えっと|じゃあ|あの|ダン|ちょっと)[、 ]*)+", "", norm(words))
        .rstrip("。?!、")
        .removesuffix("ください")
    )
    # Normalize numbers only before the value delimiter, never inside a new caption.
    prefix, sep, value = text.partition("を")
    prefix = re.sub(
        r"(?<![一二三四五六七八九十])([一二三四五六七八九十])(?=番|本目|行目|秒|分)",
        lambda m: str("〇一二三四五六七八九十".index(m[1])),
        prefix,
    )
    text = prefix + sep + value
    if not text or re.search(r"[\n。?！!]|送信して|送ってください|公開して|送っておいて", text):
        return
    try:
        sources = tables.sources()
    except (OSError, ValueError):
        sources = []
    source = next((s for s in sources if any(n in text for n in [s["title"], *s["names"]])), None)
    unsent = re.search(UNSENT, text)
    if unsent and re.fullmatch(
        r"(?:中村さんの)?(?:面談(?:の)?(?:案内|一覧|連絡|日程)?(?:で|を|、)?)?(?:LINEを)?"
        + UNSENT
        + r"(?:のは誰|のはだれ|の?人|の|の?人は誰|者|分)?(?:だけ)?(?:を)?(?:教えて|見せて|出して|表示して)?",
        text,
    ):
        choices = [s for s in sources if "確定連絡日" in s.get("columns", [])]
        if len(choices) != 1 or (
            "面談" not in text + context and (not old or old["title"] != choices[0]["title"])
        ):
            raise Changed("どの一覧の未送信ですか？")
        source = choices[0]
    else:
        unsent = None
    if (
        old
        and text in ("全部見せて", "絞り込みを解除して", "一覧に戻して", "表を更新して")
        and old["kind"] == "table"
    ):
        source = next(s for s in sources if s["title"] == old["title"])
    if source and (
        unsent
        or re.search(r"(?:見せて|出して|開いて|表示して|戻して|解除して|更新して|一覧|表|リスト)$", text)
    ):
        view = tables.table(source, tables.read(source))
        if unsent:
            cols = view["columns"]
            view["rows"] = [
                r
                for r in view["rows"]
                if r["cells"][cols.index("確定日時")].strip()
                and not r["cells"][cols.index("確定連絡日")].strip()
                and r["cells"][cols.index("受付状況")] not in ("辞退", "未提出", "")
            ]
            view["filter"] = "日時確定・連絡日の記録なし"
        return view
    # An editor request follows the same project lookup as a video request.
    text = re.sub(
        r"(?:を|の)?(?:動画)?エディター?(?:で|を)?(?=開いて$|出して$|見せて$)", "動画を", text
    )
    if re.search(r"動画|\d+本目|作品", text) and re.search(
        r"見せて$|様子(?:は|どう)?$|進捗(?:は|どう)?$|どうなった$|出して$|開いて$|どんな感じ$", text
    ):
        works = videos(room)
        query = re.sub(
            r"(?:の)?(?:動画|作品)?(?:の)?(?:を)?(?:見せて|様子(?:は|どう)?|進捗(?:は|どう)?|どうなった|出して|開いて|どんな感じ)$",
            "",
            text,
        )
        parts = [p for p in re.split("さん|の", query) if p]
        matches = [c for c in works if all(p in norm(c["title"]) for p in parts)]
        if not parts and old and old["kind"] == "video" and visible(old):
            matches = [c for c in matches if c["id"] == old["id"]]
        elif not parts:
            linked = [c for c in works if re.split("[｜|]", norm(c["title"]))[0] in context.replace("の", "")]
            matches = linked or matches
        if len(matches) > 1:
            return {
                "kind": "choices",
                "title": "動画の一覧",
                "rows": [{"id": c["id"], "label": c["title"]} for c in matches],
            }
        if matches:
            return video(room, matches[0])
        return
    if not old:
        return
    if not visible(old):
        if re.search("(?:番|行目|ここで|そこで|字幕|そこの|この内容で保存)", text):
            raise Changed("対象が画面にあるか確認できません。開き直してください。")
        return
    view = deepcopy(old)
    view.pop("notice", None)
    if text in ("やめて", "保存しないで", "変更を取り消して") and view.get("pending"):
        view.pop("pending")
        view["notice"] = "変更を取り消しました。"
        return view
    if text not in ("この内容で保存して", "この変更を保存して"):
        view.pop("pending", None)
    if view["kind"] == "choices" and text in ("これを開いて", "それを見せて", "それを開いて"):
        key = selected(view)["id"]
        return video(room, next(c for c in videos(room) if c["id"] == key))
    m = re.fullmatch(
        r"(?:クリップ|字幕|映像|動画)?"
        + NUM
        + r"(?:の(?:クリップ|行|字幕|映像|動画))?(?:を)?(?:開いて|選択して|選んで|見せて|にして|を出して|出して)?",
        text,
    )
    if m:
        row = selected(view, m[1])
        if view["kind"] == "choices":
            return video(room, next(c for c in videos(room) if c["id"] == row["id"]))
        view.update(selected=row["id"], playing=False, at=row.get("start", 0))
        return view
    if text in ("そこを読んで", "今どこ", "ここは何", "選んだのは", "そこを見せて", "今の字幕は"):
        if not visible(view):
            raise Changed("資料が表示されていません。")
        return view
    if view["kind"] == "table" and any(s["title"] == view["title"] for s in sources):
        return change_table(view, next(s for s in sources if s["title"] == view["title"]), text)
    if view["kind"] == "video":
        return change_video(view, room, text)


async def dispatch(router, words):
    stage = router.stage
    if not stage or not getattr(router.dialogue, "standalone_call", False) or stage.user_id != router.user_id:
        return None
    if not getattr(stage, "direct_allowed", False):
        return None
    from app.services.voice_stage import for_room

    async with router.stage_requests:
        if for_room(router.room_id) is not stage:
            return None
        old = stage.direct
        snapshot = dict(old) if old else None
        moment = getattr(router.dialogue, "direct_moment", None)
        if (
            snapshot
            and moment
            and re.search(r"ここ|そこ|この行|その行|そのクリップ|このクリップ|今の字幕|保存して", words)
        ):
            if moment[:2] != (snapshot["rev"], snapshot.get("selected", "")):
                return "選択が変わりました。もう一度番号を指定してください。"
            snapshot["at"] = moment[2]
        context = norm(" ".join(t["text"] for t in router.dialogue.history[-10:-1] if t["role"] == "user"))
        try:
            v = await asyncio.to_thread(operate, router.room_id, snapshot, words, context)
        except Changed as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001 - never retry a possibly committed edit
            router.record("direct_error", error_type=type(exc).__name__)
            return "資料の読み書きを確認できませんでした。開き直してください。"
        if not v:
            return None
        if v.get("notice") and ("保存しました" in v["notice"]):
            router.direct_results.append(
                {"依頼": words, "状態": "完了", "作業結果": v["title"] + " " + v["notice"]}
            )

        if for_room(router.room_id) is not stage or stage.direct is not old:
            return "画面が切り替わりました。現在の内容を確認してください。"
        v.update(rev=uuid.uuid4().hex, visible=False, index=0)
        v.pop("seen", None)
        stage._apply(v["title"], direct=v)
        if v["kind"] == "video" and (not old or old.get("id") != v["id"]):
            return v["title"] + "のタイムラインを通話画面で開きます。"
        if v.get("pending"):
            return v["pending"]["message"] + "この内容で保存しますか？"
        if v["kind"] == "choices":
            return "作品の番号を指定してください。" + "、".join(
                f"{i}番 {r['label']}" for i, r in enumerate(v["rows"][:6], 1)
            )
        return v.get("notice", "") + " " + summary(v)
