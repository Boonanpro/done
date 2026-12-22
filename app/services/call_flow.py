"""Session-local projection of observed call decisions for both screen and speech."""

import re
import uuid
from app.services import prompt_store

NODES = {
    "voice": ("通話のダン", "声で受け答えします。作業は始めません。"),
    "prefetch": (
        "話し途中の聞き取り",
        "話している間に行き先の候補を選びます。候補だけでは作業は始まりません。",
    ),
    "heard": ("話し終えた言葉", "本人が話し終えた言葉を、1回だけ振り分けに渡します。作業を始める入口はここだけです。"),
    "shortcut": ("言葉の近道", "はっきりした表示や操作の頼みを直接渡します。"),
    "router": ("振り分け", "会話と進行中の仕事から行き先を選びます。"),
    "stage": ("通話画面", "頼まれた資料や画面を開きます。"),
    "backend": ("判断役", "道具や会話の内容を確認して次の操作を決めます。"),
    "parallel": ("並行作業", "会話を続けながら、依頼された作業を進めます。"),
    "lookup": ("調べもの", "通話中に調べて結果を返します。"),
    "reply": ("返事", "通話のダンに結果を渡します。"),
}
LABELS = {
    "editor": "動画エディター",
    "flow": "指示文の地図",
    "explain": "判断の説明",
    "revise": "指示文や動作の修正",
    "direct": "表示中の資料の操作",
    "change": "作業の変更",
    "stop": "作業の停止",
    "dispatch": "通話からの依頼",
    "site": "サイト操作",
    "app": "アプリ操作",
    "make": "制作",
    "lookup": "調査",
    "dan": "ダンの開発",
    "other": "決めきれず並行作業へ",
    "work": "作業（並行作業へ）",
    "quick": "短い調べもの（Flash）",
    "reply": "返事",
    "calendar": "予定",
    "show": "画面表示",
    "status": "進み具合",
    "end": "通話終了",
    "none": "頼みではない（その場で返事）",
    "clock": "時刻",
    "contact": "連絡",
    "document": "文書",
    "message": "メッセージ",
    "rooms": "部屋",
}


def label(route):
    return LABELS.get((route or "").split(":")[0], "未判定")


def turn_of(dialogue):
    return next(
        (i for i in range(len(dialogue.history) - 1, -1, -1) if dialogue.history[i]["role"] == "user"), -1
    )


def observe(dialogue, node, route, reason, **extra):
    turn = turn_of(dialogue)
    if turn < 0 or not hasattr(dialogue, "routing_events"):
        return
    dialogue.routing_events.append(
        dict(
            turn=turn,
            node=node,
            words=dialogue.history[turn]["text"][-2000:],
            route=route,
            reason=reason,
            look=None,
            criterion="",
            ms=None,
            model="",
            **extra,
        )
    )


def snapshot(dialogue):
    grouped = {}
    for e in dialogue.routing_events:
        node = e.get("node") or ("prefetch" if e.get("preliminary") else "router")
        grouped.setdefault(e["turn"], []).append({**e, "node": node, "route": label(e.get("route"))})
    rows = []
    for i in range(len(dialogue.history) - 1, -1, -1):
        t = dialogue.history[i]
        if t["role"] != "user":
            continue
        rows.append(dict(turn=i, words=t["text"][-2000:], decisions=grouped.get(i, [])))
        if len(rows) >= 20:
            break
    return {"turns": rows}


def command(words, opened):
    text = re.sub(r"[、。！？!?\s]", "", words.splitlines()[-1] if words else "")
    if re.fullmatch(
        r"(?:今の|この|ダンの|通話の|会話の|今の会話の|今の通話の)?(?:流れ|指示文(?:の(?:地図|構成図|画面))?|振り分けの地図)(?:を|が)?(?:見せて|見せろ|見たい|出して|出せ|開いて|表示して)(?:ください|よ|や|くれる)?",
        text,
    ):
        return "flow"
    if opened and re.fullmatch(
        r"(?:そこ|ここ|この判断|その判断|今の判断)(?:って|は|を)?(?:どうなって(?:んの|るの?|ますか)|なぜ|なんで|説明して|教えて)",
        text,
    ):
        return "explain"
    if (
        opened
        and re.fullmatch(
            r"(?:そこ|ここ|その判断|この判断)(?:の[^。？！?]{1,50})?を(?:短く|長く)?(?:直して|修正して|変更して)(?:ください)?",
            text,
        )
        and not re.search(r"ない|やめ|仮に|もし|送信|公開", words)
    ):
        return "revise"
    return ""


def active(stage, user, session):
    from app.services.voice_stage import for_room

    return bool(
        stage
        and user
        and stage.user_id == user
        and stage.session_id == session
        and getattr(stage, "direct_allowed", False)
        and for_room(stage.room_id) is stage
    )


def opened(stage):
    return (getattr(stage, "direct", None) or {}).get("kind") == "flow"


def context(stage):
    from app.services.call_direct import visible

    if not opened(stage) or not visible(stage.direct):
        return ""
    view = stage.direct
    choice = view.get("selected", "")
    rows = snapshot(stage.dialogue)["turns"]
    pinned = view.get("flow_turn")
    if pinned is not None:
        rows = [r for r in rows if r["turn"] == pinned]
        if not rows:
            return ""
    node = choice or "router"
    found = None
    for row in rows:
        found = next(
            (
                e
                for e in reversed(row["decisions"])
                if (not choice and e["node"] in ("router", "shortcut") or e["node"] == choice)
                and e["route"] not in ("判断の説明", "指示文や動作の修正", "通話からの依頼")
                and (not e.get("preliminary") or choice == "prefetch")
            ),
            None,
        )
        if not found and choice and any(e["node"] == choice for e in row["decisions"]):
            found = next(e for e in reversed(row["decisions"]) if e["node"] == choice)
        if found:
            node = found["node"]
            break
    title, description = NODES.get(node, NODES["router"])
    result = f"{title}。{description}"
    pid = view.get("prompt")
    if pid:
        item = prompt_store.entry(pid)
        result += f" 選択中の指示文は「{item['title']}」。{item.get('when', '')}"
        if item.get("kind") == "probability":
            result += f" 現在の下限は{float(prompt_store.text(pid)):.0%}です。"

    if found:
        p = found.get("probability")
        result += (
            f" この時は{found['route']}" + (f"（{p:.0%}）" if p is not None else "") + "。" + found["reason"]
        )
    elif choice and choice != "voice":
        result += (
            " 選んだ発言でここを通った記録はありません。"
            if pinned is not None
            else " 直近にここを通った記録はありません。"
        )
    return result


def set_open(stage, desired, version):
    """Overlay the current scene. A new scene supersedes the map and its return target."""
    if stage.version != version:
        return False
    if opened(stage) == desired:
        return True
    if desired:
        stage.direct = dict(
            kind="flow", title="指示文 · 会話の流れ", rows=[{"id": k} for k in NODES],
            rev=uuid.uuid4().hex, visible=False, index=0, underlay=stage.direct,
        )
    else:
        stage.direct = stage.direct.get("underlay")
        if stage.direct:
            # Wait for the restored screen to confirm the current row or playhead.
            stage.direct["visible"] = False
    stage.dialogue.flow_open = desired
    # Keep the draft, page or result underneath, without recording a new scene.
    stage._apply(stage.caption)
    return True


def show(stage, user, session, explain=False):
    from app.services.call_direct import visible

    if not active(stage, user, session):
        return dict(displayed=False, message="今の通話画面を確認できません。")
    if explain:
        detail = context(stage)
        return dict(displayed=bool(detail), message=detail or "選択中の場所を確認できません。")
    set_open(stage, True, stage.version)
    return dict(displayed=bool(visible(stage.direct)), message="通話画面に指示文の地図を開きます。")


def tool_event(dialogue, name, output):
    if name in ("start_work", "steer_job", "run_in_background"):
        node, route = "parallel", "make"
    elif name in ("show_editor_on_stage", "show_page_on_stage", "call_flow", "show_on_stage"):
        node, route = "stage", {"show_editor_on_stage": "editor", "call_flow": "flow"}.get(name, "show")
    elif name in ("web_search", "read_page", "search_records"):
        node, route = "lookup", "lookup"
    else:
        node, route = "backend", "other"
    failed = isinstance(output, dict) and (output.get("error") or output.get("accepted") is False)
    observe(
        dialogue, node, route, "道具からエラーが返りました。" if failed else "道具の実行結果が返りました。"
    )


def history_event(row):
    phase = row["phase"]
    if phase == "heard_handed":
        return "heard", NODES["heard"][0]
    if phase == "promise_unrouted":
        node = {"editor": "shortcut", "flow": "shortcut", "promise": "heard", "heard": "heard"}.get(
            row.get("why")
        )
        if node:
            return node, NODES[node][0]
    if phase == "prefetch_judged":
        return "prefetch", "話し途中の聞き取り"
    if phase == "route_job_started":
        return "parallel", "作業を委譲"
    if phase == "route_chosen":
        return "router", "振り分け"
    if phase == "call_branch" and row.get("node") in NODES:
        return row["node"], NODES[row["node"]][0]
    return None


def history_detail(row):
    if row["phase"] == "route_job_started":
        return "並行作業が始まりました。"
    if row["phase"] == "prefetch_judged":
        return {
            "wait": "続きを待つ",
            "search": "調査の候補",
            "work": "作業の候補",
            "talk": "会話",
            "read": "読み取りの候補",
        }.get(row.get("result"), "候補を確認")
    if row.get("why"):
        return NODES[history_event(row)[0]][1]
    p = row.get("probability")
    return label(row.get("route")) + (f" {p:.0%}" if p is not None else "") + " " + (row.get("reason") or "")


def replay_log(dialogue, row):
    event = history_event(row)
    if event:
        node, _ = event
        reason = row.get("reason") or (
            "当時の記録には判断の理由が残っていません。" if node == "router" else history_detail(row)
        )
        observe(
            dialogue,
            node,
            row.get("route") or "dispatch",
            reason,
            probability=row.get("probability"),
            preliminary=node == "prefetch",
            recorded_at=row["at"],
        )
