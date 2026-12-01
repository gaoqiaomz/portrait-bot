"""本地核心逻辑自测：作者识别 / 目录匹配 / 归档 / 密码解压。"""
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import extract, organize  # noqa: E402

ROOT = Path(__file__).resolve().parent / "sandbox"


class Cfg:
    def __init__(self, d):
        self.d = d

    def get(self, k, default=None):
        cur = self.d
        for part in k.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return default if cur is None else cur


PATTERNS = [
    {"name": "社团(作者)", "regex": r'^\s*[\[【（(][^\[\]【】]{0,40}[\[【（(](?P<author>[^\[\]【】（）()]{1,64})[\]】）)]'},
    {"name": "开头方括号", "regex": r'^\s*[\[【（(]\s*(?P<author>[^\[\]【】（）()]{1,64}?)\s*[\]】）)]'},
    {"name": "at", "regex": r"[@＠](?P<author>[A-Za-z0-9_.\-]{2,64})"},
    {"name": "作者 - 标题", "regex": r'^(?P<author>[^\[\]【】（）()\-–—_]{2,40}?)\s*[-–—]\s+\S'},
    {"name": "作者_标题", "regex": r'^(?P<author>[^\[\]【】（）()_]{2,40})_[^_]{2,}'},
]
STRIP = ["pixiv", "fanbox", "合集"]
CFG = Cfg({
    "organize": {
        "author_patterns": PATTERNS,
        "author_strip_suffix": STRIP,
        "author_aliases": {"ＡＢＣ": "ABC"},
        "fuzzy_threshold": 0.9,
        "auto_use_fuzzy": False,
        "unknown_author": "未识别作者",
        "on_conflict": "merge",
        "flatten_single_root": True,
    }
})

CASES = [
    ("[ABC] 夏の思い出.zip", "ABC"),
    ("[社团 (ABC)] 夏の思い出.rar", "ABC"),
    ("ABC - 夏の思い出.7z", "ABC"),
    ("ABC_夏の思い出_001.zip", "ABC"),
    ("@abc_art 图包.zip", "abc_art"),
    ("[ＡＢＣ] テスト.zip", "ABC"),          # 全角 -> 别名
    ("夏の思い出.zip", None),
    ("[ABC] 图包 pixiv.zip", "ABC"),          # 后缀噪声词
]


def test_detect():
    bad = 0
    for name, expect in CASES:
        got, rule = organize.detect_author(name, PATTERNS, STRIP, {"ＡＢＣ": "ABC"})
        mark = "ok " if got == expect else "FAIL"
        if got != expect:
            bad += 1
        print(f"  [{mark}] {name!r:42} -> {got!r:12} rule={rule}")
    return bad


def test_target_and_place():
    lib = ROOT / "library"
    shutil.rmtree(ROOT, ignore_errors=True)
    lib.mkdir(parents=True)
    for d in ("abc", "Def Artist", "未识别作者"):
        (lib / d).mkdir()

    print("  exact ->", organize.resolve_target(lib, "abc", CFG))
    t = organize.resolve_target(lib, "DEF Artist", CFG)
    print(f"  normalized -> {t.how} {t.path}")
    t2 = organize.resolve_target(lib, "Def Artst", CFG)
    print(f"  fuzzy(no auto) -> {t2.how} path={t2.path} note={t2.note} {t2.candidates}")
    t3 = organize.resolve_target(lib, "Brand New", CFG)
    print(f"  new -> {t3.how} path={t3.path}")

    # 归档：单根目录 + 多文件
    src = ROOT / "work" / "extracted"
    (src / "夏の思い出" / "001").mkdir(parents=True)
    (src / "夏の思い出" / "001" / "a.jpg").write_text("x")
    (src / "readme.txt").write_text("y")
    dest, note = organize.place_pack(src, lib / "abc", "[ABC] 夏の思い出", CFG)
    print(f"  place(multi) -> {dest} / {note} / exists={dest.exists() if dest else None}")

    src2 = ROOT / "work" / "extracted2"
    (src2 / "单根包").mkdir(parents=True)
    (src2 / "单根包" / "b.jpg").write_text("z")
    dest2, note2 = organize.place_pack(src2, lib / "abc", "[ABC] 单根包", CFG)
    print(f"  place(single root) -> {dest2} / {note2}")

    # 重复归档 -> merge
    src3 = ROOT / "work" / "extracted3"
    (src3 / "单根包").mkdir(parents=True)
    (src3 / "单根包" / "b.jpg").write_text("dup")
    dest3, note3 = organize.place_pack(src3, lib / "abc", "[ABC] 单根包", CFG)
    print(f"  place(merge) -> {dest3} / {note3}")
    print("  最终树：")
    for p in sorted(lib.rglob("*")):
        print("   ", p.relative_to(lib))
    return 0


def test_extract():
    work = ROOT / "arc"
    work.mkdir(parents=True, exist_ok=True)
    plain = work / "plain"
    (plain / "inner").mkdir(parents=True, exist_ok=True)
    (plain / "inner" / "001.jpg").write_bytes(b"\xff\xd8" + b"0" * 500)
    zpath = work / "[ABC] plain.zip"
    with zipfile.ZipFile(zpath, "w") as z:
        for p in plain.rglob("*"):
            if p.is_file():
                z.write(p, p.relative_to(plain))

    # 当前沙箱里 7z 是假的（指向 zip 的 shim），这里验证回退链：7z 不可用 -> unzip
    real_7z = extract.SEVENZIP
    extract.SEVENZIP = None
    res = extract.extract_archive(zpath, work / "out_plain", ["nope"])
    print(f"  无密码 zip（unzip 回退）-> ok={res.ok} pwd={res.password} files={res.files}")
    extract.SEVENZIP = real_7z

    # 构造加密 zip（ZipCrypto），验证密码本顺序命中
    enc_src = work / "enc_src"
    enc_src.mkdir(exist_ok=True)
    (enc_src / "secret.jpg").write_bytes(b"\xff\xd8" + b"1" * 300)
    enc = work / "[ABC] secret.zip"
    r = subprocess.run(["/usr/bin/zip", "-j", "-P", "SecondPwd", str(enc), str(enc_src / "secret.jpg")],
                       capture_output=True, text=True)
    print(f"  生成加密包 rc={r.returncode}")

    extract.SEVENZIP = None
    res2 = extract.extract_archive(enc, work / "out_enc", ["wrong1", "SecondPwd", "wrong2"])
    print(f"  加密 zip（密码本）-> ok={res2.ok} pwd={res2.password!r} files={res2.files}")
    extract.SEVENZIP = real_7z

    # 密码错误的分类必须是 wrong_password，不能混成“解压失败”
    extract.SEVENZIP = None
    res3 = extract.extract_archive(enc, work / "out_bad", ["nope1", "nope2"])
    print(f"  全错密码 -> ok={res3.ok} reason={res3.reason!r} tried={res3.tried}")
    assert res3.reason == "wrong_password" and res3.tried == 2, res3
    res4 = extract.extract_archive(enc, work / "out_empty", [])
    print(f"  空密码本 -> ok={res4.ok} reason={res4.reason!r}")
    assert res4.reason == "no_passwords", res4
    bad = work / "坏包.zip"
    bad.write_bytes(b"not a zip" * 20)
    res5 = extract.extract_archive(bad, work / "out_corrupt", ["x"])
    print(f"  假压缩包 -> ok={res5.ok} reason={res5.reason!r}")
    assert res5.reason == "corrupt", res5
    extract.SEVENZIP = real_7z

    # RAR 必须先上官方 unrar：新版 WinRAR 的 RAR5，p7zip 16.02 会误报密码错
    assert extract.tool_chain(Path("a.rar")) == ["unrar", "7z", "unar"], extract.tool_chain(Path("a.rar"))
    assert extract.tool_chain(Path("a.zip"))[0] == "7z", extract.tool_chain(Path("a.zip"))
    print("  工具链顺序 -> rar: unrar/7z/unar，zip: 7z 优先")

    # 验证 7z 命令行拼装（用假的 _run 拦截，不依赖真实 7z）
    captured = []
    orig_run = extract._run

    def fake_run(cmd, on_progress=None):
        captured.append(cmd)
        out = Path([c for c in cmd if c.startswith("-o")][-1][2:])
        out.mkdir(parents=True, exist_ok=True)
        (out / "ok.jpg").write_bytes(b"x")
        return 0, "Everything is Ok"

    extract.SEVENZIP = "/usr/bin/7z"
    extract._run = fake_run
    res6 = extract.extract_archive(enc, work / "out_fake", ["pw1", "pw2"])
    extract._run = orig_run
    extract.SEVENZIP = real_7z
    print(f"  argv 拼装 -> ok={res6.ok} 首次命令: {' '.join(captured[0][:9])} ...")
    assert "-bsp1" in captured[0] and any(c == "-mcp=936" for c in captured[0]), captured[0]
    return 0


def test_decide_author():
    """规则 + 库目录综合判定：什么时候采用、什么时候报冲突、什么时候不瞎猜。"""
    lib = ROOT / "decide" / "library"
    shutil.rmtree(ROOT / "decide", ignore_errors=True)
    for d in ("痴猫ss", "ABC", "Cat"):
        (lib / d).mkdir(parents=True)

    cfg = Cfg({"organize": {"library_match": True, "library_min_score": 80,
                            "author_strip_suffix": STRIP}})
    cases = [
        ("痴猫ss NO.236 明日方舟 陈 旗袍 [19P].rar", None, "痴猫ss", 90, False),
        ("新作 by 痴猫ss 打包.rar", None, "痴猫ss", 80, False),
        ("ABCDE.zip", None, None, 0, False),          # 不能因为前缀像就瞎认
        ("[Dog] Cat food.zip", "Dog", "Dog", 80, False),  # 规则优先，不改成 Cat
        ("痴猫ss 作品 [社团 (标签)].zip", "标签", "标签", 90, True),  # 强证据冲突
        ("ABC - 夏.zip", "ABC", "ABC", 100, False),
        ("完全无关.zip", None, None, 0, False),
    ]
    for name, ra, want_author, want_score, want_conflict in cases:
        d = organize.decide_author(name, lib, cfg, regex_author=ra, strip=STRIP)
        ok = (d.author == want_author and d.score == want_score
              and bool(d.conflict) == want_conflict)
        mark = "ok " if ok else "FAIL"
        print(f"  [{mark}] {name[:30]:32} regex={str(ra):6} -> {d.author!r} {d.score}分"
              + (" 冲突" if d.conflict else ""))
        assert ok, (name, d)


def test_known_author():
    """库里已有作者目录名出现在文件名开头时，应当能认出来。"""
    lib = ROOT / "kaw" / "library"
    shutil.rmtree(ROOT / "kaw", ignore_errors=True)
    (lib / "痴猫ss").mkdir(parents=True)
    (lib / "ABC").mkdir()

    cases = [
        ("痴猫ss NO.236 明日方舟 陈 旗袍 [19P-115MB].rar", "痴猫ss"),
        ("ABC - 夏の思い出.zip", "ABC"),
        ("ABC_001.zip", "ABC"),
        ("ABCDE.zip", None),          # 边界不对，不能误吃
        ("完全无关.zip", None),
    ]
    for name, want in cases:
        got, _rule = organize.match_known_author(name, lib)
        mark = "ok " if got == want else "FAIL"
        print(f"  [{mark}] {name!r:48} -> {got!r}")
        assert got == want, (name, got, want)


def test_library_writable():
    """图库不可写时要抛 LibraryError，而不是让任务死在某行 mkdir。"""
    ro = ROOT / "readonly"
    shutil.rmtree(ro, ignore_errors=True)
    ro.mkdir(parents=True)
    organize.ensure_library(ro)          # 可写时不抛
    ro.chmod(0o500)
    try:
        try:
            organize.ensure_library(ro)
            print("  [FAIL] 只读目录应当报错")
        except organize.LibraryError as e:
            print(f"  [ok ] 只读目录报 LibraryError：{str(e)[:60]}")
    finally:
        ro.chmod(0o755)


if __name__ == "__main__":
    print("== 1. 作者识别 ==")
    bad = test_detect()
    print("== 2. 目录匹配与归档 ==")
    test_target_and_place()
    print("== 3. 解压（含密码本）==")
    test_extract()
    print("== 4. 规则+库目录综合判定 ==")
    test_decide_author()
    print("== 4b. 库内已有作者前缀匹配 ==")
    test_known_author()
    print("== 5. 图库可写性检查 ==")
    test_library_writable()
    print(f"\n结论：作者识别失败 {bad} 条")
