"""大模型仲裁：本地规则和库匹配都拿不准时，才请模型判断放哪个目录。

设计原则：
1. 只在 uncertain 时调用，正常包一次都不调
2. 只发候选目录（默认 30 个），不发整个库；库本身小于 30 个就全发
3. 任何异常（超时/无 key/返回乱）都当作“没有答案”，退回到原来的待确认流程
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Callable

from .settings import read_key_file

# 进程内调用计数（按天重置）。不落盘，重启归零，够用了。
_usage = {"day": "", "count": 0, "tokens": 0}

SYSTEM_PROMPT = """你是图片收藏库的管理员。给你一个压缩包的文件名，以及图库里已有的作者文件夹，判断这个包该放进哪个文件夹。

只输出一行 JSON，不要任何解释：
{"folder": "已有文件夹名（必须从列表里原样照抄）", "new_author": "需要新建的作者名", "confidence": 0到100的整数}

规则：
1. 优先用已有文件夹，避免同一个作者分裂成多个目录
2. folder 和 new_author 只填一个，另一个留空字符串 ""
3. 文件名里的流水号/期号/页数/体积不是作者，例如 154_、NO.236、[127P+7V-1.88GB]、[94P]
4. 作者名通常是画师名/@handle/社团名，可能含中文、日文、韩文、英文；人名保留原写法
5. 真判断不出来就把两个都留空
"""


def key_file(cfg) -> Path:
    return Path(cfg.get("llm.key_file", "/config/llm.key"))


def _env_key(cfg) -> str:
    env_name = cfg.get("llm.api_key_env", "LLM_API_KEY") or "LLM_API_KEY"
    return (os.environ.get(env_name, "") or "").strip()


def _api_key(cfg) -> str:
    """优先级：WebUI 保存的密钥文件 > 环境变量(.env) > config.yaml 里的 llm.api_key。

    网页填写的最优先，这样在 UI 里改了立刻生效、重启也还是它；
    想退回 .env 里的值，在网页上勾「清除」即可。
    """
    return (read_key_file(key_file(cfg))
            or _env_key(cfg)
            or str(cfg.get("llm.api_key", "") or "").strip())


def key_source(cfg) -> str:
    """密钥当前来自哪里：file(网页保存) / env(.env) / config(yaml) / 空。"""
    if read_key_file(key_file(cfg)):
        return "file"
    if _env_key(cfg):
        return "env"
    if str(cfg.get("llm.api_key", "") or "").strip():
        return "config"
    return ""


def mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 10:
        return key[:3] + "***"
    return f"{key[:6]}…{key[-4:]}"


def available(cfg) -> bool:
    return bool(cfg.get("llm.enabled", False)) and bool(_api_key(cfg))


def _roll_day() -> str:
    today = time.strftime("%Y-%m-%d")
    if _usage["day"] != today:
        _usage["day"] = today
        _usage["count"] = 0
        _usage["tokens"] = 0
    return today


def budget_left(cfg) -> int:
    """今天还能调几次。llm.daily_limit<=0 表示不限。"""
    _roll_day()
    limit = int(cfg.get("llm.daily_limit", 200) or 0)
    if limit <= 0:
        return 10 ** 9
    return max(0, limit - int(_usage["count"]))


def stats() -> dict:
    _roll_day()
    return {"day": _usage["day"], "calls": _usage["count"], "tokens": _usage["tokens"]}


def _post(url: str, payload: dict, key: str, timeout: float) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _parse(text: str) -> dict | None:
    """从模型回复里抠出 JSON；抠不出来就当没有答案。"""
    if not text:
        return None
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    folder = str(data.get("folder") or "").strip()
    new_author = str(data.get("new_author") or "").strip()
    try:
        conf = int(data.get("confidence") or 0)
    except (TypeError, ValueError):
        conf = 0
    if not folder and not new_author:
        return None
    return {"folder": folder, "new_author": new_author, "confidence": conf}


def should_ask(decision, cfg) -> tuple[bool, str]:
    """要不要为这个包调用模型。返回 (是否调用, 原因)。

    原则：**本地已经匹配到库内已有目录，就不调**；只有需要新建目录时才问，
    这样模型的价值集中在「这个新名字是不是库里某个人的另一种写法」上。
    """
    if not available(cfg):
        return False, "未配置密钥或未启用"
    min_score = int(cfg.get("organize.library_min_score", 80) or 80)
    conflict = bool(decision.conflict)
    if decision.author and not conflict and int(decision.score or 0) >= min_score:
        return False, f"本地已匹配库内目录「{decision.author}」（{decision.score}分）"
    # 剩下的都是「要新建目录」的情况（含完全认不出）：由 call_on_new 决定要不要问
    if not conflict and not cfg.get("llm.call_on_new", True):
        return False, "需要新建目录，但 llm.call_on_new 已关闭"
    left = budget_left(cfg)
    if left <= 0:
        return False, "今日调用已达上限（llm.daily_limit）"
    reason = "规则与库里证据冲突" if conflict else "本地没匹配上"
    return True, f"{reason}，需要仲裁（今日剩余 {left} 次）"


def choose(filename: str, candidates: list[str], cfg,
           log: Callable[[str], None] | None = None,
           api_key: str | None = None) -> dict | None:
    """让模型在候选目录里挑一个，或给出新作者名。失败返回 None。

    api_key 用于「测试连接」：传了就用它，不落盘、不影响已保存的配置。
    """
    say = log or (lambda _m: None)
    key = (api_key or "").strip() or _api_key(cfg)
    if not key:
        say("没有可用密钥")
        return None
    base = str(cfg.get("llm.base_url", "https://api.deepseek.com/v1")).rstrip("/")
    model = str(cfg.get("llm.model", "deepseek-flash"))
    timeout = float(cfg.get("llm.timeout", 20) or 20)

    listing = "\n".join(f"- {c}" for c in candidates) if candidates else "（图库为空）"
    user = f"文件名：{filename}\n\n已有文件夹：\n{listing}"

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user},
        ],
        "temperature": 0,
        "max_tokens": 300,
        "stream": False,
    }

    # DeepSeek 默认开启「思考模式」，会先输出大段推理再给答案；对本任务（回一行 JSON）
    # 纯属浪费，而且 max_tokens 容易被推理吃光导致 content 为空。这里显式关掉。
    # 只对 DeepSeek 端点发这个字段，避免其他 OpenAI 兼容服务因未知参数报 400。
    host = urlparse(base).netloc.lower()
    if "deepseek" in host:
        mode = str(cfg.get("llm.thinking", "disabled") or "disabled")
        payload["thinking"] = {"type": "enabled" if mode == "enabled" else "disabled"}
    try:
        _roll_day()
        _usage["count"] += 1
        resp = _post(f"{base}/chat/completions", payload, key, timeout)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        say(f"大模型请求失败 HTTP {e.code}：{body}")
        return None
    except Exception as e:  # noqa: BLE001
        say(f"大模型请求失败：{type(e).__name__} {e}")
        return None

    try:
        text = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        say("大模型返回格式异常")
        return None

    usage = resp.get("usage") or {}
    try:
        _usage["tokens"] += int(usage.get("total_tokens") or 0)
    except (TypeError, ValueError):
        pass
    ans = _parse(text)
    if ans:
        ans["usage"] = {
            "prompt": usage.get("prompt_tokens"),
            "completion": usage.get("completion_tokens"),
        }
        say(f"大模型判定：folder={ans['folder']!r} new={ans['new_author']!r} "
            f"置信度={ans['confidence']} tokens={usage.get('prompt_tokens')}"
            f"+{usage.get('completion_tokens')}")
    else:
        say(f"大模型没给出可用结果：{str(text)[:80]}")
    return ans


def pick_folder(answer: dict, candidates: list[str], norm_key) -> str | None:
    """把模型给的 folder 名映射回真实存在的目录（允许大小写/全半角差异）。"""
    folder = (answer.get("folder") or "").strip()
    if not folder:
        return None
    for c in candidates:
        if c == folder:
            return c
    want = norm_key(folder)
    for c in candidates:
        if norm_key(c) == want:
            return c
    return None
