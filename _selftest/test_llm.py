"""大模型仲裁的自测：不联网，验证解析、映射、失败兜底。"""
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import llm, organize  # noqa: E402

ROOT = Path(__file__).resolve().parent / "llmtest"
FAILS = 0


class Cfg:
    def __init__(self, **over):
        self.d = {
            "llm": {"enabled": True, "base_url": "https://x/v1", "model": "m",
                    "api_key_env": "LLM_API_KEY_TEST", "max_candidates": 30, "timeout": 5},
            "organize": {"library_min_score": 80},
        }
        for k, v in over.items():
            self.d.setdefault(k, {}).update(v)

    def get(self, k, default=None):
        cur = self.d
        for part in k.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur


def check(name, cond, extra=""):
    global FAILS
    print(f"  [{'ok ' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        FAILS += 1


def test_parse():
    cases = [
        ('{"folder": "痴猫ss", "new_author": "", "confidence": 92}', "痴猫ss", ""),
        ('```json\n{"folder":"", "new_author":"Son Ye Eun","confidence":80}\n```', "", "Son Ye Eun"),
        ('好的：{"folder":"ABC","new_author":"","confidence":70} 以上。', "ABC", ""),
        ('{"folder": "", "new_author": "", "confidence": 0}', None, None),
        ("我不知道", None, None),
        ("", None, None),
        ('{"folder": "X", "new_author": "", "confidence": "高"}', "X", ""),
    ]
    for text, want_folder, want_new in cases:
        r = llm._parse(text)
        if want_folder is None and want_new is None:
            check(f"解析 {text[:24]!r}", r is None, str(r))
        else:
            check(f"解析 {text[:24]!r}", r and r["folder"] == want_folder
                  and r["new_author"] == want_new, str(r))


def test_pick_folder():
    cands = ["痴猫ss", "ABC", "Son Ye Eun"]
    check("精确匹配", llm.pick_folder({"folder": "ABC"}, cands, organize.norm_key) == "ABC")
    check("全半角/大小写", llm.pick_folder({"folder": "abc"}, cands, organize.norm_key) == "ABC")
    check("不在候选里", llm.pick_folder({"folder": "不存在"}, cands, organize.norm_key) is None)
    check("空 folder", llm.pick_folder({"folder": ""}, cands, organize.norm_key) is None)


def test_choose_ok():
    import os
    os.environ["LLM_API_KEY_TEST"] = "sk-test"
    calls = []

    def fake_post(url, payload, key, timeout):
        calls.append((url, payload, key))
        return {"choices": [{"message": {"content":
                '{"folder": "Son Ye Eun", "new_author": "", "confidence": 88}'}}],
                "usage": {"prompt_tokens": 420, "completion_tokens": 28}}

    orig = llm._post
    llm._post = fake_post
    try:
        ans = llm.choose("154_Son Ye Eun (손예은) Hacker B [94P-1.78GB].rar",
                         ["痴猫ss", "Son Ye Eun"], Cfg())
    finally:
        llm._post = orig

    check("请求发出", len(calls) == 1)
    check("URL 正确", calls[0][0] == "https://x/v1/chat/completions", calls[0][0])
    check("带密钥", calls[0][2] == "sk-test")
    check("候选进了 prompt", "Son Ye Eun" in calls[0][1]["messages"][1]["content"])
    check("解析出目录", ans and ans["folder"] == "Son Ye Eun")
    check("token 统计", ans and ans["usage"]["prompt"] == 420)


def test_choose_fail():
    import os
    os.environ["LLM_API_KEY_TEST"] = "sk-test"
    orig = llm._post
    try:
        llm._post = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        check("异常返回 None", llm.choose("x.zip", ["a"], Cfg()) is None)

        llm._post = lambda *a, **k: {"choices": [{"message": {"content": "看不懂"}}]}
        check("乱回答返回 None", llm.choose("x.zip", ["a"], Cfg()) is None)

        llm._post = lambda *a, **k: {"oops": 1}
        check("结构异常返回 None", llm.choose("x.zip", ["a"], Cfg()) is None)
    finally:
        llm._post = orig
        os.environ.pop("LLM_API_KEY_TEST", None)
        check("没 key 时 available=False", not llm.available(Cfg()))


def test_shortlist():
    lib = ROOT / "library"
    shutil.rmtree(ROOT, ignore_errors=True)
    for i in range(60):
        (lib / f"作者{i:02d}").mkdir(parents=True)
    (lib / "Son Ye Eun").mkdir()

    got = organize.shortlist("154_Son Ye Eun (손예은) Hacker B [94P].rar", lib, [], n=30)
    check("库大时只发 30 个", len(got) == 30, f"发了 {len(got)}")
    check("相关目录被挑中", "Son Ye Eun" in got, str(got[:3]))

    small = ROOT / "small"
    for d in ("AA", "BB"):
        (small / d).mkdir(parents=True, exist_ok=True)
    check("库小就全发", organize.shortlist("x.zip", small, [], n=30) == ["AA", "BB"])


class D:
    """假的 AuthorDecision，只有 should_ask 用到的三个字段。"""

    def __init__(self, author=None, score=0, conflict=""):
        self.author, self.score, self.conflict = author, score, conflict


def test_should_ask():
    """核心策略：本地已匹配库内目录就不调，需要新建才调。"""
    import os
    os.environ["LLM_API_KEY_TEST"] = "sk-test"

    on = Cfg()
    off = Cfg(llm={"enabled": False})

    check("本地匹配上 -> 不调", llm.should_ask(D("ABC", 100), on)[0] is False,
          llm.should_ask(D("ABC", 100), on)[1])
    check("90 分也算匹配上 -> 不调", llm.should_ask(D("ABC", 90), on)[0] is False)
    check("规则猜出但库里没有 -> 调", llm.should_ask(D("ABC", 0), on)[0] is True,
          llm.should_ask(D("ABC", 0), on)[1])
    check("75 分（低于阈值）-> 调", llm.should_ask(D("ABC", 75), on)[0] is True)
    check("完全没认出来 -> 调", llm.should_ask(D(None, 0), on)[0] is True)
    check("有冲突 -> 调", llm.should_ask(D("ABC", 95, "规则和库打架"), on)[0] is True)

    no_new = Cfg(llm={"call_on_new": False})
    check("关掉 call_on_new：新建时不调", llm.should_ask(D("ABC", 0), no_new)[0] is False)
    check("关掉 call_on_new：冲突仍然调", llm.should_ask(D("ABC", 95, "打架"), no_new)[0] is True)

    check("未启用 -> 不调", llm.should_ask(D("ABC", 0), off)[0] is False)


def test_budget():
    llm._usage.update({"day": "", "count": 0, "tokens": 0})
    cap = Cfg(llm={"daily_limit": 2})
    check("初始剩余 2", llm.budget_left(cap) == 2)
    llm._usage["count"] = 2
    check("用完剩余 0", llm.budget_left(cap) == 0)
    check("用完就不问了", llm.should_ask(D(None, 0), cap)[0] is False,
          llm.should_ask(D(None, 0), cap)[1])
    unlim = Cfg(llm={"daily_limit": 0})
    check("0 表示不限", llm.budget_left(unlim) > 1000)
    llm._usage["count"] = 5
    llm._usage["day"] = "1999-01-01"
    check("跨天自动归零", llm.budget_left(cap) == 2)
    stats = llm.stats()
    check("统计可读", stats["calls"] == 0 and stats["day"] != "1999-01-01", str(stats))


def test_thinking():
    """DeepSeek 默认开思考模式，会把 max_tokens 花在推理上；只对该端点显式关掉。"""
    import os
    os.environ["LLM_API_KEY_TEST"] = "sk-test"
    caps = []

    def fake(url, payload, key, timeout):
        caps.append(payload)
        return {"choices": [{"message": {"content": '{"folder":"A","new_author":"","confidence":90}'}}]}

    orig = llm._post
    llm._post = fake
    try:
        llm.choose("x.zip", ["A"], Cfg(llm={"base_url": "https://api.deepseek.com"}))
        check("DeepSeek 默认关思考", caps[-1].get("thinking") == {"type": "disabled"},
              str(caps[-1].get("thinking")))
        check("max_tokens 留够", caps[-1].get("max_tokens", 0) >= 300,
              str(caps[-1].get("max_tokens")))
        class Mini:
            """不给 model 字段，验证代码里的默认值。"""
            def __init__(self, d):
                self.d = d

            def get(self, k, default=None):
                cur = self.d
                for part in k.split("."):
                    if not isinstance(cur, dict) or part not in cur:
                        return default
                    cur = cur[part]
                return default if cur is None else cur

        llm.choose("x.zip", ["A"], Mini({"llm": {"base_url": "https://api.deepseek.com",
                                                "api_key_env": "LLM_API_KEY_TEST"}}))
        check("默认模型是现役的", caps[-1].get("model") == "deepseek-flash", caps[-1].get("model"))

        llm.choose("x.zip", ["A"], Cfg(llm={"base_url": "https://api.deepseek.com",
                                            "thinking": "enabled"}))
        check("可显式打开思考", caps[-1].get("thinking") == {"type": "enabled"})

        llm.choose("x.zip", ["A"], Cfg(llm={"base_url": "https://api.openai.com/v1"}))
        check("非 DeepSeek 不发该字段", "thinking" not in caps[-1], str(list(caps[-1].keys())))
    finally:
        llm._post = orig
        os.environ.pop("LLM_API_KEY_TEST", None)


def test_similar_folder():
    lib = ROOT / "similar"
    shutil.rmtree(lib, ignore_errors=True)
    for d in ("痴猫ss", "Son Ye Eun", "ABC"):
        (lib / d).mkdir(parents=True)

    r = organize.find_similar_folder("痴猫ss", lib, [])
    check("完全同名 -> 复用", r and r[0] == "痴猫ss" and r[1] == 1.0, str(r))
    r = organize.find_similar_folder("痴猫SS", lib, [])
    check("大小写差异 -> 复用", r and r[0] == "痴猫ss", str(r))
    r = organize.find_similar_folder("SonYeEun", lib, [])
    check("去掉空格 -> 复用", r and r[0] == "Son Ye Eun", str(r))
    r = organize.find_similar_folder("ABC_", lib, [])
    check("多一个下划线 -> 复用", r and r[0] == "ABC", str(r))
    check("完全不相干 -> None", organize.find_similar_folder("喵喵lock", lib, []) is None)


def main() -> int:
    ROOT.mkdir(parents=True, exist_ok=True)
    print("== 1. 回复解析 ==")
    test_parse()
    print("== 2. 目录映射 ==")
    test_pick_folder()
    print("== 3. 正常调用 ==")
    test_choose_ok()
    print("== 4. 失败兜底 ==")
    test_choose_fail()
    print("== 5. 候选裁剪 ==")
    test_shortlist()
    print("== 6. 何时才调用模型 ==")
    test_should_ask()
    print("== 7. 每日调用上限 ==")
    test_budget()
    print("== 8. 模型给的新名字能否复用已有目录 ==")
    test_similar_folder()
    print("== 9. 思考模式与模型名 ==")
    test_thinking()
    print(f"\n结论：{'全部通过' if FAILS == 0 else f'{FAILS} 项失败'}")
    return 0 if FAILS == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
