import json
from pathlib import Path

ROUTE = """返回 {"groups":[{"ids":["新消息ID"],"matter":null或已有事项编号,"title":"事项标题",
"action":"ignore|reply|lookup|ask","reason":"判断依据","draft":"答复正文或空字符串",
"question":"需要杨博决定的问题或空字符串","lookup":"需要查的单一事实或空字符串",
"owner_reply":"已处理这批来信的杨博回复ID或空字符串"}]}。待分配消息必须全部且只分配一次，按事项分组。
引用已知事项时沿用其编号。待分配消息的ID只能来自 incoming。matters 和 history 仅供理解，
owner_reply 必须是 history 中杨博在本组最后一条消息之后亲自答复本组问题的消息。
杨博在群里回复另一人，或在私聊里问另一件事，都不能算已处理。不要把预览草稿当成已经说过的话。
lookup 应写明对象、时间和口径。reply 的 draft 必须有内容。ask 要给具体问题。"""
LOOKUP = """返回 {"action":"reply或ask","draft":"给同事的完整答复","reason":"判断依据",
"question":"需要杨博补什么或空字符串","refs":[{"name":"提供的资料名称","quote":"连续逐字短引"}]}。
只使用 sources 核实问题。reply 必须给可核实的逐字短引，能支撑答复里的数字、时点和结论。
无资料、材料缺项或冲突时返回 ask。不得把对方原话当作资料。"""
DECIDE = """返回 {"action":"reply|ask|lookup|ignore|wait","draft":"给对方的最终回复或空字符串",
"reason":"处理依据","question":"必须再次请杨博决定的具体问题或空字符串","lookup":"要核实的事实或空字符串"}。
owner_instruction 是杨博只针对本事项给你的内部指示或背景。自行决定下一步；条件明确就 reply，缺资料可 lookup，
确实存在未决定的问题才 ask。杨博说不用回复时 ignore，让你等一等或他会亲自回时 wait。严守披露范围，
不要转述只供你理解的内部背景。区分杨博已经做的事、他允许做的事和你实际能做的事。"""
MATCH_REPLIES = """返回 {"matches":[{"matter":事项编号,"owner_reply":"本人回复ID"}]}。
根据同一对话中的前后文，逐条判断 owner_messages 哪些已明确回答了 waiting 中的哪件事。
必须由杨博向提问人回答；发起另一个问题、演练指令、回复别人、谈同一个大主题、指代不清都不要匹配。
context 是飞书前文。每个事项最多给一条确切答复；同一条消息只有明确分别回答多个问题时才可匹配多件事。
没有确定匹配就返回空数组。"""
CHECK = """返回 {"owner_reply":"明确回复本事项、时间晚于最新来信的杨博消息ID，或空字符串",
"uncertain":false}。检查杨博是否亲自回答了 incoming 里的这件事。若存在可能是对本事项的回复且无法区分，
把 uncertain 设为 true。群里回复其他事项和明确无关内容都不算。"""


def brief(m, me):
    return {
        "id": m["id"],
        "at": m["at"],
        "sender": m["name"],
        "owner": m["sender"] == me,
        "parent": m["parent"],
        "root": m["root"],
        "text": m["text"][:1800],
    }


def clean(value, limit=2400):
    return value.strip()[:limit] if isinstance(value, str) else ""


def draft_text(text):
    text = clean(text, 4000).removeprefix("【自动】").strip()
    if not text or "<at " in text or "@_user_" in text:
        raise ValueError("草稿为空或包含飞书收件人标记。")
    return text


def need(question, reason="需要本人判断。"):
    return {"action": "ask", "draft": "", "reason": reason, "question": question, "refs": []}


def validate_decision(raw, allowed):
    if not isinstance(raw, dict) or raw.get("action") not in allowed:
        raise ValueError("模型未返回有效处理方式。")
    d = {k: clean(raw.get(k)) for k in ("reason", "draft", "question", "lookup", "title", "owner_reply")}
    d.update(action=raw["action"], refs=[])
    if d["action"] == "reply":
        d["draft"] = draft_text(d["draft"])
    if d["action"] in ("lookup", "ask") and not d["lookup" if d["action"] == "lookup" else "question"]:
        raise ValueError("模型未说明需要查什么或决定什么。")
    return d


def load_sources(manifest, chat):
    path = Path(manifest)
    if not path.exists():
        return []
    records = json.loads(path.read_text(encoding="utf-8")).get(chat, [])
    if not isinstance(records, list) or len(records) > 12:
        raise ValueError("每个会话最多指定 12 份文本资料。")
    sources = []
    for record in records:
        p = (path.parent / record["path"]).resolve(strict=True)
        if p.suffix.lower() not in (".txt", ".md", ".csv") or p.stat().st_size > 80000:
            raise ValueError("资料须为 80 KB 以内的 txt、md 或 csv。")
        name = record["name"]
        if not isinstance(name, str) or not name or any(s["name"] == name for s in sources):
            raise ValueError("资料名称缺失或重复。")
        sources.append({"name": name, "text": p.read_text(encoding="utf-8")})
    return sources


def lookup(ask, manifest, chat, packet, task):
    sources = load_sources(manifest, chat)
    if not sources:
        return need(
            "这次要查“" + task + "”。你能提供可在本会话引用的资料或直接给出答案吗？",
            "这个飞书会话还没有获准引用的资料。",
        )
    raw = ask(LOOKUP, {"task": task, "matter": packet, "sources": sources})
    result = validate_decision(raw, ("reply", "ask"))
    if result["action"] == "reply":
        texts = {s["name"]: s["text"] for s in sources}
        refs = raw.get("refs")
        if (
            not isinstance(refs, list)
            or not refs
            or not all(
                isinstance(r, dict)
                and isinstance(r.get("quote"), str)
                and r["quote"].strip()
                and r["quote"] in texts.get(r.get("name"), "")
                for r in refs
            )
        ):
            return need("查到的内容缺少可核对的原文。你想引用哪份资料？", "未通过资料短引核对。")
        result["refs"] = [{"name": r["name"], "quote": r["quote"]} for r in refs]
    return result
