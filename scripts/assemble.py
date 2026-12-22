#!/usr/bin/env python3
"""将人工编排的章纲、写法及分段资料组装成独立的 Markdown 写作包。"""
import argparse
from collections import namedtuple
import hashlib
import json
import os
from pathlib import Path
import re
import sys

PLAN, SCENE = ("起因", "行动", "结果", "追读"), ("入场", "场面", "情绪", "信息")
VOLUME = re.compile(r"## 第(\d+)卷\s+(\d+)-(\d+)\s+(.+)", re.ASCII)
NOTE = re.compile(r"@(\*|[0-9,-]+(?:\s*,\s*[0-9,-]+)*)\s+\[([^\[\]]+)\]\s+(.+)", re.ASCII)
SPAN_RE = re.compile(r"(\d+)(?:-(\d+))?", re.ASCII)
PLAN_HEAD = re.compile(r"## 第(\d+)章\s+(.+)", re.ASCII)
SCENE_HEAD = re.compile(r"## 第(\d+)章(?:\s+(.+))?", re.ASCII)
BASE_TAG = re.compile(r"^(?:文风|声纹)(?:-|$)")
CHECK_TAG = re.compile(r"^自检(?:-|$)")
VOICE_TAG = re.compile(r"^声纹-(.+)$")
STATE_TAG = re.compile(r"^(?:伤势|资产|物品|位置|权限)-(.+)$")
STAGE_NUM_RE = re.compile(r"阶段\s*(\d+)", re.ASCII)
_RE_CJK = re.compile(r"[\u4e00-\u9fff]")
_RE_PUNC = re.compile(r"[\u3000-\u303f\uff00-\uffef]")
_RE_RUNS = re.compile(r"[A-Za-z0-9_]+")
_RE_HEX = re.compile(r"[0-9a-fA-F]+")
DEFAULT_WARN_CHARS, ERR_LIMIT = 0, 20
CACHE_FILE, CACHE_VERSION = ".blueprint-cache.json", 1

Book = namedtuple("Book", "title volumes notes text")
VolumeData = namedtuple("VolumeData", "num start end name plans scenes notes preamble has_sections plan_text scene_text")


class NoteStore:
    """区间式 @ 资料存储：避免将 @* 展开为 O(notes * chapters) 巨型字典，保持插入顺序与按需切片。"""
    __slots__ = ("_entries", "_key_spans")

    def __init__(self):
        self._entries = []      # [(key, val, [(a, b), ...]), ...]
        self._key_spans = {}    # key -> [(a, b), ...]

    def add(self, key, val, spans):
        """添加一条 @ 资料，返回与同文件已有同名标签重叠的章号集合（无重叠返回空 list）。"""
        existing = self._key_spans.setdefault(key, [])
        dups = []
        accepted = []
        for a, b in spans:
            overlap = []
            for ea, eb in existing:
                lo, hi = (a if a > ea else ea), (b if b < eb else eb)
                if lo <= hi:
                    overlap.append((lo, hi))
            if overlap:
                for lo, hi in overlap:
                    dups.extend(range(lo, hi + 1))
                # 仅登记未重叠片段（与旧逐章逻辑保持一致：已有保留旧值，新片段写入新值）
                cur = a
                for lo, hi in sorted(overlap):
                    if cur < lo:
                        accepted.append((cur, lo - 1))
                    if hi + 1 > cur:
                        cur = hi + 1
                if cur <= b:
                    accepted.append((cur, b))
            else:
                accepted.append((a, b))
            # 更新本条内的已占用区间，捕获同条自身重叠（如 @1-3,2-4）
            existing.extend(accepted[-len(accepted):] if overlap else [(a, b)])
        if accepted:
            self._entries.append((key, val, accepted))
        return dups

    def slice_range(self, start, end):
        """仅提取与 [start, end] 相交的区间条目，返回 [(key, val, [(lo, hi), ...]), ...]。"""
        out = []
        for key, val, spans in self._entries:
            clipped = []
            for a, b in spans:
                lo, hi = (a if a > start else start), (b if b < end else end)
                if lo <= hi:
                    clipped.append((lo, hi))
            if clipped:
                out.append((key, val, clipped))
        return out

    def for_chapter(self, n):
        """按插入顺序返回第 n 章命中的 {key: val}。"""
        row = {}
        for key, val, spans in self._entries:
            for a, b in spans:
                if a <= n <= b:
                    row[key] = val
                    break
        return row

    def materialize_range(self, start, end):
        """仅在 [start, end] 内构建 {n: {key: val}}，供单卷高频迭代使用。"""
        by_ch = {}
        for key, val, spans in self.slice_range(start, end):
            for a, b in spans:
                for n in range(a, b + 1):
                    by_ch.setdefault(n, {})[key] = val
        return by_ch

    def digest_range(self, start, end):
        """计算 [start, end] 内生效 @ 条目的确定性哈希。"""
        h = hashlib.sha256()
        for key, val, spans in self.slice_range(start, end):
            h.update(f"{key}\0{val}\0{spans}\n".encode("utf-8"))
        return h.hexdigest()


class BatchError(ValueError):
    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__(self.errors[0] if self.errors else "")


def require(cond, msg):
    if not cond:
        raise ValueError(msg)


def _token_stats(text: str):
    """返回线性可加的 (cjk, punc, asc, run_chars, total_len) 五元组（跨换行符严格可加）。"""
    if not text:
        return (0, 0, 0, 0, 0)
    cjk = len(_RE_CJK.findall(text))
    punc = len(_RE_PUNC.findall(text))
    asc = run_chars = 0
    for w in _RE_RUNS.findall(text):
        lw = len(w)
        run_chars += lw
        asc += (lw + 2) // 3 if lw >= 8 and _RE_HEX.fullmatch(w) else (lw + 3) // 4
    return (cjk, punc, asc, run_chars, len(text))


def _tokens_from_stats(stats) -> int:
    cjk, punc, asc, run_chars, total_len = stats
    if total_len == 0:
        return 0
    other = total_len - cjk - punc - run_chars
    return max(1, round(cjk * 0.90 + punc * 0.85 + asc + other * 0.40))


def estimate_tokens(text: str) -> int:
    """零依赖离线 Token 估算（基于 o200k_base 中文网文/Markdown 校准）。"""
    return _tokens_from_stats(_token_stats(text))


def read_text(path):
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            return fh.read().replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeDecodeError as err:
        raise ValueError(f"{path} 编码错误（需 UTF-8）：{err}") from err


def step_fence(line, fence):
    if fence:
        return (None if len(line) >= len(fence) and set(line) == {fence[0]} else fence), True
    for ch in ("`", "~"):
        if line.startswith(ch * 3) and ch not in line.lstrip(ch):
            return ch * (len(line) - len(line.lstrip(ch))), True
    return None, False


def iter_lines(source, path, errors):
    fence, start_line = None, 0
    for i, raw in enumerate(source, 1):
        prev, (fence, skip) = fence, step_fence(line := raw.strip(), fence)
        start_line = i if prev is None and fence is not None else start_line
        if not skip:
            yield i, line
    if fence is not None:
        errors.append(f"{path}:{start_line} 代码块未闭合")


def match_field(line, fields):
    text = line[2:].lstrip() if line.startswith("- ") else line
    for sep, err in (("：", None), (":", "请使用中文冒号“：”")):
        key, hit, val = text.partition(sep)
        if hit:
            k, v = (
                (key[2:-2], val) if len(key) > 4 and key.startswith("**") and key.endswith("**")
                else (key[2:], val[2:]) if len(key) > 2 and key.startswith("**") and val.startswith("**")
                else (key, val)
            )
            if k in fields:
                return (k, None, err) if err else (k, v.strip(), None)
    return None, None, None


def format_spans(nums):
    parts, a, b = [], nums[0], nums[0]
    for n in nums[1:]:
        if n == b + 1:
            b = n
        else:
            parts.append(f"{a}-{b}" if a != b else str(a))
            a = b = n
    return ",".join(parts + [f"{a}-{b}" if a != b else str(a)])


def atomic_write(path, data, *, ensure_dir=True):
    if ensure_dir:
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(data)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def marker(body):
    return "<!-- webnovel-blueprint " + hashlib.sha256(body.encode()).hexdigest() + " -->\n"


def chapter_facts(book_notes, vol_notes, n):
    bf = book_notes.for_chapter(n) if isinstance(book_notes, NoteStore) else book_notes.get(n, {})
    vf = vol_notes.for_chapter(n) if isinstance(vol_notes, NoteStore) else vol_notes.get(n, {})
    return {**bf, **vf}


def add_notes(source, path, start, end, notes, errors, stop_at=None):
    is_store = isinstance(notes, NoteStore)
    for i, line in iter_lines(source, path, errors):
        if stop_at is not None and i >= stop_at:
            break
        if not line.startswith("@"):
            continue
        where, m = f"{path}:{i}", NOTE.fullmatch(line)
        if not (m and m[2].strip()):
            errors.append(f"{where} 应为 @1-3,7 [标签] 事实")
            continue
        scope, key, val, dups, spans = m[1], m[2].strip(), m[3].strip(), [], []
        for span in (s.strip() for s in (f"{start}-{end}" if scope == "*" else scope).split(",")):
            if not (r := SPAN_RE.fullmatch(span)):
                errors.append(f"{where} 无效章段 {span}")
            elif (a := int(r[1])) > (b := int(r[2] or r[1])):
                errors.append(f"{where} 章段起止倒置 {span}")
            elif not (start <= a and b <= end):
                errors.append(f"{where} 章段越界 {span}（有效范围 {start}-{end}）")
            else:
                spans.append((a, b))
        if spans:
            if is_store:
                dups = notes.add(key, val, spans)
            else:
                for a, b in spans:
                    for n in range(a, b + 1):
                        row = notes.setdefault(n, {})
                        dups.append(n) if key in row else row.__setitem__(key, val)
        if dups:
            errors.append(f"{where} 第{format_spans(sorted(set(dups)))}章 [{key}] 重叠")


def load_book(root, errors):
    path = root / "全书.md"
    text = read_text(path)
    source = text.split("\n") if text else []
    require(source and re.fullmatch(r"#\s+\S.*", source[0].strip(), re.ASCII), f"{path} 首行应为 # 书名")
    volumes, last, first_vol = {}, None, None
    for i, line in iter_lines(source, path, errors):
        if line.startswith("## "):
            if not (m := VOLUME.fullmatch(line)):
                errors.append(f"{path}:{i} 卷标题应为 ## 第1卷 1-20 卷名")
            elif not (0 < (start := int(m[2])) <= (end := int(m[3])) and (v := int(m[1])) > 0):
                errors.append(f"{path}:{i} 卷号或章段错误")
            else:
                if last is not None and last != (v - 1, start - 1):
                    errors.append(f"{path}:{i} 卷号或章段不连续")
                first_vol, last = first_vol or i, (v, end)
                volumes.setdefault(v, (start, end, m[4].strip()))
        elif first_vol is not None and line.startswith("@"):
            errors.append(f"{path}:{i} 卷标题下不可放 @ 资料，请移至对应 Vxxx/细纲.md 首章前")
    if not volumes:
        raise BatchError(errors) if errors else ValueError(f"{path} 缺少卷表")
    notes = NoteStore()
    add_notes(source, path, min(s for s, _, _ in volumes.values()), max(e for _, e, _ in volumes.values()), notes, errors, stop_at=first_vol)
    return Book(source[0].strip()[1:].strip(), volumes, notes, text)


def _parse_chapter_heading(line, where, start, end, expected_n, fields, plan_titles, rows, errors):
    if not (m := (PLAN_HEAD if fields == PLAN else SCENE_HEAD).fullmatch(line)):
        errors.append(f"{where} 章标题格式错误")
        return {}, expected_n
    if (n := int(m[1])) > end:
        errors.append(f"{where} 第{n}章超出卷末第{end}章")
        return {}, expected_n
    if n != expected_n:
        errors.append(f"{where} 应为第{expected_n}章")
    title, current = (m[2] or "").strip(), {}
    if fields == SCENE and title and plan_titles and n in plan_titles and title != plan_titles[n]:
        errors.append(f"{where} 章名“{title}”与细纲“{plan_titles[n]}”不一致，请核对是否串章")
    if n not in rows and n >= start:
        rows[n], expected_n = (title, current), n + 1
    return current, expected_n


def _parse_chapter_field(line, where, fields, current, errors):
    if line.startswith("@"):
        errors.append(f"{where} 资料请放到细纲首章前")
        return
    key, val, hint = match_field(line, fields)
    if hint or key is None or key in current or not val:
        errors.append(f"{where} {hint or '字段错误、重复或为空'}")
        if key is not None:
            current.setdefault(key, "")
    else:
        current[key] = val


def _parse_preamble_line(line, where, start, fields, pre, errors):
    if line.startswith("@"):
        if fields != PLAN:
            errors.append(f"{where} 资料请放到细纲首章前")
        pre["run"].clear()
        return
    if hm := re.match(r"^#{3,}\s+(.+)", line):
        pre["cur_sec"] = (hm[1].strip(), [])
        pre["sections"].append(pre["cur_sec"])
        pre["run"].clear()
        return
    key, _, hint = match_field(line, fields)
    if key is None and hint is None:
        pre["run"].clear()
    elif not (fields == PLAN and pre["cur_sec"] is not None and line.startswith("- ")):
        errors.append(f"{where} 检测到字段行但缺少章标题（如 ## 第{start}章）")
    else:
        pre["run"].add(key or line)
        pre["orphan"] = pre["orphan"] or where
        if len(pre["run"]) >= 2:
            errors.append(f"{where} 检测到连续章节字段但缺少章标题（如 ## 第{start}章）")
    if not re.match(r"^#+\s", line):
        (pre["cur_sec"][1] if pre["cur_sec"] is not None else pre["plain"]).append(line)


def read_chapters(path, start, end, fields, errors, *, vol_notes=None, plan_titles=None):
    if not path.exists():
        return {}, "", [], False
    text = read_text(path)
    source = text.split("\n") if text else []
    rows, current, first_ch, fence, fence_line, expected_n = {}, None, None, None, 0, start
    pre = {"sections": [], "plain": [], "cur_sec": None, "run": set(), "orphan": None}
    for i, raw in enumerate(source, 1):
        line = raw.strip()
        if current is None:
            prev, (fence, skip) = fence, step_fence(line, fence)
            fence_line = i if prev is None and fence is not None else fence_line
            if skip:
                continue
        if not line:
            continue
        where = f"{path}:{i}"
        if line.startswith("## "):
            first_ch = first_ch or i
            current, expected_n = _parse_chapter_heading(line, where, start, end, expected_n, fields, plan_titles, rows, errors)
        elif current is not None:
            _parse_chapter_field(line, where, fields, current, errors)
        else:
            _parse_preamble_line(line, where, start, fields, pre, errors)
    if fence is not None:
        errors.append(f"{path}:{fence_line} 代码块未闭合")
    if not rows and pre["orphan"]:
        errors.append(f"{pre['orphan']} 检测到字段行但缺少章标题（如 ## 第{start}章）")
    sections = pre["sections"]
    preamble = next((s[1] for s in sections if "入卷" in s[0]), sections[0][1]) if sections else pre["plain"]
    errors.extend(f"{path} 第{n}章缺 {'、'.join(m)}" for n, (_, row) in rows.items() if (m := [k for k in fields if k not in row]))
    if fields == PLAN and vol_notes is not None and fence is None:
        add_notes(source, path, start, end, vol_notes, errors, stop_at=first_ch)
    return rows, text, preamble, bool(sections)


def load_volume(root, v, start, end, name, errors, *, read_scenes=True, check_dest=True, allow_partial=None):
    folder, dest, vol_notes = root / f"V{v:03d}", root / f"V{v:03d}" / "写作包", NoteStore()
    if check_dest and dest.exists() and not dest.is_dir():
        errors.append(f"{dest} 已存在且不是目录")
    plans, plan_text, preamble, has_sec = read_chapters(folder / "细纲.md", start, end, PLAN, errors, vol_notes=vol_notes)
    scenes, scene_text = ({}, "")
    if read_scenes:
        scenes, scene_text, _, _ = read_chapters(folder / "写法.md", start, end, SCENE, errors, plan_titles={n: t for n, (t, _) in plans.items()})
    if allow_partial is not None:
        size = end - start + 1
        if allow_partial and len(scenes) > len(plans):
            errors.append(f"第{v}卷写法超过已有细纲（细纲 {len(plans)} 章，写法 {len(scenes)} 章）")
        elif not allow_partial and scenes and len(plans) != size:
            errors.append(f"第{v}卷请先完成整卷细纲")
    return VolumeData(v, start, end, name, plans, scenes, vol_notes, preamble, has_sec, plan_text, scene_text)


def load_prev_volume(root, book, prev_v):
    if prev_v not in book.volumes:
        return None
    pstart, pend, pname = book.volumes[prev_v]
    pfolder, perrs, serrs = root / f"V{prev_v:03d}", [], []
    pplans, ptext, preamble, has_sec = read_chapters(pfolder / "细纲.md", pstart, pend, PLAN, perrs)
    if perrs or pend not in pplans:
        return None
    pscenes, stext, _, _ = read_chapters(pfolder / "写法.md", pstart, pend, SCENE, serrs, plan_titles={n: t for n, (t, _) in pplans.items()})
    if serrs:
        pscenes, stext = {}, ""
    return VolumeData(prev_v, pstart, pend, pname, pplans, pscenes, NoteStore(), preamble, has_sec, ptext, stext)


def load_encoder(name):
    if not name:
        return None
    try:
        import tiktoken
        return tiktoken.get_encoding(name)
    except Exception as err:
        raise ValueError(f"无法加载计数器，请检查 tiktoken 和编码缓存，或省略 --encoding。{err}") from err


def render(title, v, name, n, plan, scene, facts):
    """纯函数渲染单章写作包，仅依赖本章源稿与全书/本卷 @ 资料。"""
    body_facts = {k: val for k, val in facts.items() if not CHECK_TAG.match(k)}
    custom_checks = [val for k, val in facts.items() if CHECK_TAG.match(k)]
    out = [f"# 《{title.strip('《》') or title}》第{v}卷 {name} · 第{n}章 {plan[0]}", ""]
    if body_facts:
        out += ["## 本章适用"] + [f"- {k}：{val}" for k, val in body_facts.items()] + [""]
    for heading, fields, row in (("剧情", PLAN, plan[1]), ("落笔", SCENE, scene[1])):
        out += ["## " + heading] + [f"- {k}：{row[k]}" for k in fields] + [""]
    if custom_checks:
        out += ["## 成文自检"] + [f"- [ ] {val}" for val in custom_checks] + [""]
    body = "\n".join(out)
    return marker(body) + body, len(body)


def format_context(book, vol, first, last, prev_vol=None):
    """按已解析卷数据拼接本批 context，不触发磁盘读取。"""
    out, warn_preamble = [f"第{vol.num}卷 {vol.name} · 第{first}至{last}章"], None
    if first > vol.start:
        prev = vol.plans[first - 1][1]
        out.append(f"上章结果：{prev['结果']} 追读：{prev['追读']}")
        if (first - 1) in vol.scenes:
            ps = vol.scenes[first - 1][1]
            out.append(f"上章落笔：入场：{ps['入场']} 情绪：{ps['情绪']} 信息：{ps['信息']}")
    else:
        text = " ".join(vol.preamble)
        if text and not vol.has_sections and len(text) > 400:
            warn_preamble = f"提示：卷首入卷条件偏长（{len(text)} 字符），建议用 ### 入卷条件 分节防膨胀"
        out.append((text if text.startswith("入卷条件：") else f"入卷条件：{text}") if text else "卷首，请核对入卷条件。")
        if prev_vol is not None and prev_vol.end in prev_vol.plans:
            pplan = prev_vol.plans[prev_vol.end][1]
            out.append(f"上卷末章结果：{pplan['结果']} 追读：{pplan['追读']}")
            if prev_vol.end in prev_vol.scenes:
                ps = prev_vol.scenes[prev_vol.end][1]
                out.append(f"上卷末章落笔：情绪：{ps['情绪']} 信息：{ps['信息']}")
    grouped = {}
    for n in range(first, last + 1):
        for item in chapter_facts(book.notes, vol.notes, n).items():
            grouped.setdefault(item, []).append(n)
    out += [f"@{'本批' if len(ns) == last - first + 1 else format_spans(ns)} [{k}] {val}" for (k, val), ns in grouped.items()]
    out += [f"第{n}章 {vol.plans[n][0]} " + " ".join(f"{k}：{vol.plans[n][1][k]}" for k in PLAN) for n in range(first, last + 1)]
    return "\n".join(out), warn_preamble


def emit_context(book, vol, first, last, prev_vol, encoder):
    result, warn_preamble = format_context(book, vol, first, last, prev_vol)
    if warn_preamble:
        print(warn_preamble, file=sys.stderr)
    print(result)
    tok_line = f"\n{encoder.name} 摘录 {len(encoder.encode_ordinary(result))} tokens" if encoder else ""
    print(f"本批摘录 {len(result)} 字符{tok_line}", file=sys.stderr)


def cmd_context(root, book, span, encoding_name):
    first, last = span
    chosen = [(v, row) for v, row in book.volumes.items() if row[0] <= first <= last <= row[1]]
    require(chosen, "请选择同卷内有效的起止章号")
    v, (start, end, name) = chosen[0]
    errors = []
    vol = load_volume(root, v, start, end, name, errors, read_scenes=(first > start), check_dest=False)
    if errors:
        raise BatchError(errors)
    require(last in vol.plans, f"细纲尚未写到第{last}章")
    encoder = load_encoder(encoding_name)
    emit_context(book, vol, first, last, load_prev_volume(root, book, v - 1) if first == start else None, encoder)
    return 0


def _print_skill_metrics(tok):
    sroot = Path(__file__).resolve().parent.parent
    smd = sroot / "SKILL.md"
    docs = ([smd] if smd.is_file() else []) + sorted((sroot / "references").glob("*.md"))
    rows = [(p.relative_to(sroot), len(t := read_text(p)), tok(t)) for p in docs]
    print("静态 Skill Prompt 体检：\n" + "\n".join(f"  {r}：{c} 字符 / {k} tokens" for r, c, k in rows)
          + f"\n  静态合计：{sum(c for _, c, _ in rows)} 字符 / {sum(k for _, _, k in rows)} tokens")


def iter_packages(book, vol, warn_chars):
    """从内存源稿逐章渲染，文件检查只在同步路径执行。"""
    b_map = book.notes.materialize_range(vol.start, vol.end) if isinstance(book.notes, NoteStore) else book.notes
    v_map = vol.notes.materialize_range(vol.start, vol.end) if isinstance(vol.notes, NoteStore) else vol.notes
    for n, scene in vol.scenes.items():
        facts = {**b_map.get(n, {}), **v_map.get(n, {})}
        data, length = render(book.title, vol.num, vol.name, n, vol.plans[n], scene, facts)
        yield n, facts, data, length, 0 < warn_chars < length


def _bigrams(text):
    chars = _RE_CJK.findall(text)
    return {chars[i] + chars[i + 1] for i in range(len(chars) - 1)} if len(chars) >= 2 else set()


def _merge_spans(spans):
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for a, b in ordered[1:]:
        pa, pb = merged[-1]
        if a <= pb + 1:
            merged[-1] = (pa, max(pb, b))
        else:
            merged.append((a, b))
    return merged


def cmd_audit(book, parsed_vols, args):
    """0-Token 确定性静态审计：声纹串期、卷级覆写回流、未出场挂声纹、状态断档、撞名与密度离群。"""
    findings = []  # [(level, code, msg)]

    # 1. 声纹阶段单调性 + 2. 角色名收集（全范围）
    voice_timeline = {}  # role -> [(ch, stage_num)]
    roles = set()
    for vol in parsed_vols:
        b_map = book.notes.materialize_range(vol.start, vol.end)
        v_map = vol.notes.materialize_range(vol.start, vol.end)
        # 1a. 卷级覆写到期后全书旧状态误回流检测
        b_spans_by_key = {}
        for k, _, spans in book.notes.slice_range(vol.start, vol.end):
            b_spans_by_key.setdefault(k, []).extend(spans)
        v_spans_by_key = {}
        for k, _, spans in vol.notes.slice_range(vol.start, vol.end):
            v_spans_by_key.setdefault(k, []).extend(spans)
        for k, v_spans in v_spans_by_key.items():
            if k not in b_spans_by_key or CHECK_TAG.match(k) or k == "文风":
                continue
            b_merged = _merge_spans(b_spans_by_key[k])
            v_merged = _merge_spans(v_spans)
            for _, vb in v_merged:
                nxt = vb + 1
                if nxt <= vol.end and any(ba <= nxt <= bb for ba, bb in b_merged) and not any(va <= nxt <= vb2 for va, vb2 in v_merged):
                    findings.append(("WARN", "OVERRIDE_REVERT", f"V{vol.num:03d} 第{nxt}章 [{k}] 卷级覆写到期后回流为全书旧设定，请确认是有意恢复还是漏延区间"))

        # 1b. 持久化状态卷内断档检测（[伤势/资产/物品/位置/权限-*]）
        state_ch = {}
        for n in range(vol.start, vol.end + 1):
            facts = {**b_map.get(n, {}), **v_map.get(n, {})}
            for k, val in facts.items():
                if vm := VOICE_TAG.match(k):
                    role = vm[1].strip()
                    roles.add(role)
                    if sm := STAGE_NUM_RE.search(val):
                        voice_timeline.setdefault(role, []).append((n, int(sm[1])))
                    # 3. 声纹挂载与出场匹配（仅当该章已有细纲或写法且角色名 >=2 字时检查）
                    if len(role) >= 2 and (n in vol.plans or n in vol.scenes):
                        blob = ""
                        if n in vol.plans:
                            blob += vol.plans[n][0] + "".join(vol.plans[n][1].values())
                        if n in vol.scenes:
                            blob += vol.scenes[n][0] + "".join(vol.scenes[n][1].values())
                        if role not in blob:
                            findings.append(("WARN", "VOICE_UNAPPEARED", f"V{vol.num:03d} 第{n}章 挂载 [{k}] 但本章细纲/写法未出现“{role}”，疑似噪音挂载"))
                elif sm2 := STATE_TAG.match(k):
                    roles.add(sm2[1].strip())
                    state_ch.setdefault(k, []).append(n)
        for k, chs in state_ch.items():
            spans = _merge_spans([(c, c) for c in chs])
            if len(spans) >= 2:
                gap_desc = "、".join(f"{a}-{b}" if a != b else str(a) for a, b in spans)
                findings.append(("INFO", "STATE_GAP", f"V{vol.num:03d} [{k}] 存在非连续区间（{gap_desc}），请确认中间章节是否遗漏持久化状态"))

        # 4. 单章密度离群 & 相邻章复读预警
        if len(vol.plans) >= 4:
            plens = sorted(sum(len(v) for v in row.values()) for _, row in vol.plans.values())
            med = plens[len(plens) // 2]
            if med >= 80:
                for n, (_, row) in sorted(vol.plans.items()):
                    clen = sum(len(v) for v in row.values())
                    if clen < med * 0.45 and clen < 60:
                        findings.append(("WARN", "THIN_CHAPTER", f"V{vol.num:03d} 第{n}章 细纲仅 {clen} 字（卷中位数 {med} 字），疑似稀疏注水或漏写"))
            ordered_p = sorted(vol.plans.items())
            for (n1, (_, r1)), (n2, (_, r2)) in zip(ordered_p, ordered_p[1:]):
                if n2 != n1 + 1:
                    continue
                g1, g2 = _bigrams(r1["行动"] + r1["结果"]), _bigrams(r2["行动"] + r2["结果"])
                if len(g1) >= 8 and len(g2) >= 8:
                    sim = len(g1 & g2) / len(g1 | g2)
                    if sim > 0.55:
                        findings.append(("WARN", "ADJACENT_REPEAT", f"V{vol.num:03d} 第{n1}-{n2}章 行动/结果 2-gram 重合度 {sim:.0%}，疑似相邻章套路复读"))

    # 1c. 检查声纹阶段单调性（跨卷有效）
    for role, seq in sorted(voice_timeline.items()):
        seq.sort()
        prev_ch, prev_st = seq[0]
        for ch, st in seq[1:]:
            if st < prev_st:
                findings.append(("P0", "VOICE_REGRESS", f"第{ch}章 [声纹-{role}] 退回阶段{st}（第{prev_ch}章已达阶段{prev_st}），疑似串期回退"))
            elif st > prev_st + 1:
                findings.append(("WARN", "VOICE_SKIP", f"第{ch}章 [声纹-{role}] 从阶段{prev_st}（第{prev_ch}章）直接跳至阶段{st}，请核对过渡依据"))
            prev_ch, prev_st = ch, st

    # 5. 角色命名碰撞检测（共享首字或尾字且长度 >=2）
    cjk_roles = sorted(r for r in roles if len(r) >= 2 and len(_RE_CJK.findall(r)) == len(r))
    for idx, r1 in enumerate(cjk_roles):
        for r2 in cjk_roles[idx + 1:]:
            if r1[-1] == r2[-1] or (len(r1) == len(r2) and r1[0] == r2[0]):
                reason = f"同尾字“{r1[-1]}”" if r1[-1] == r2[-1] else f"同姓同字长（{r1[0]}）"
                findings.append(("INFO", "NAME_SIMILAR", f"角色命名相近：{r1} / {r2}（{reason}），请确认非无意撞名"))

    p0 = sum(1 for lv, _, _ in findings if lv == "P0")
    warn = sum(1 for lv, _, _ in findings if lv == "WARN")
    info = sum(1 for lv, _, _ in findings if lv == "INFO")
    print(f"=== 0-Token 静态硬账审计（扫描 {len(parsed_vols)} 卷）===")
    print(f"结果汇总：P0 {p0} 条，WARN {warn} 条，INFO {info} 条")
    for lv, code, msg in findings:
        print(f"[{lv}][{code}] {msg}")
    return 1 if (p0 > 0 or warn > 0) else 0


def _parse_checks_sections(text):
    """从 references/checks.md 解析 01-35 组行、跨组推演与题材加查条目。"""
    groups = {}
    cross = {}
    genres = []
    section = None
    cur_cross = None
    for line in text.splitlines():
        if line.startswith("## 跨组推演"):
            section = "cross"
            continue
        if line.startswith("## 题材加查"):
            section = "genre"
            continue
        if section is None and line.startswith("|"):
            m = re.match(r"^\|\s*(\d{2})\s+", line)
            if m:
                groups[int(m[1])] = line
        elif section == "cross":
            if line.startswith("### "):
                cur_cross = line[4:].strip()
                cross[cur_cross] = [line]
            elif cur_cross is not None and line.strip():
                cross[cur_cross].append(line)
        elif section == "genre" and line.startswith("- "):
            genres.append(line)
    return groups, cross, genres


def _extract_platform_rules(audit_text, platform):
    out = []
    targets = {"fanqie": ("番茄视角",), "qidian": ("起点视角",), "both": ("番茄视角", "起点视角", "双平台")}[platform]
    for line in audit_text.splitlines():
        if any(line.startswith(f"- **{t}**") for t in targets):
            out.append(line)
    return out


def cmd_checklist(args):
    """按成熟度、平台与题材动态切片输出精简检查单，砍掉无关规则 Token 噪音。"""
    sroot = Path(__file__).resolve().parent.parent
    checks_text = read_text(sroot / "references" / "checks.md")
    audit_text = read_text(sroot / "references" / "audit.md")
    groups, cross, genres = _parse_checks_sections(checks_text)

    if args.stage == "brain":
        keep = set(range(1, 5))
    elif args.stage == "coarse":
        keep = set(range(1, 28)) | {35}
    else:
        keep = set(range(1, 36))

    out = [f"# 定向质检检查单（阶段：{args.stage}｜平台：{args.platform}｜题材：{args.genre or '通用'}）", ""]
    out += ["## 命中检查组", "|组|a|b|c|d|", "|---|---|---|---|---|"]
    for gid in sorted(keep):
        if gid in groups:
            out.append(groups[gid])

    plat_lines = _extract_platform_rules(audit_text, args.platform)
    if plat_lines:
        out += ["", "## 平台阅读试验"] + plat_lines

    kws = [k.strip() for k in re.split(r"[,，、/\s]+", args.genre or "") if k.strip()]
    if kws:
        matched_genres = [g for g in genres if any(kw in g for kw in kws)]
        if matched_genres:
            out += ["", "## 命中题材加查"] + matched_genres
        # 按关键词精确带入相关跨组推演（如长生/金融/玄幻带入金融跨组，其余带入人物变化/时空）
        matched_cross = []
        for title, lines in cross.items():
            if any(kw in title for kw in kws) or (
                "金融" in title and any(kw in ("玄幻", "仙侠", "长生", "经营", "都市", "历史", "权谋") for kw in kws)
            ):
                matched_cross.append("\n".join(lines))
        if matched_cross:
            out += ["", "## 命中跨组推演"] + matched_cross
    elif args.stage == "full":
        out += ["", "## 跨组推演索引（按需触发）"] + [f"- {t}" for t in cross]

    result = "\n".join(out) + "\n"
    full_tok = estimate_tokens(checks_text)
    slice_tok = estimate_tokens(result)
    saved = (1 - slice_tok / full_tok) * 100 if full_tok else 0.0
    sys.stdout.write(result)
    print(f"精简检查单 {len(result)} 字符 / {slice_tok} tokens（较全量 checks.md {full_tok} tokens 节省 {saved:.1f}%）", file=sys.stderr)
    return 0


def cmd_split(root, book, args):
    """将整卷待写章节一次性切分为无状态自包含批次（支持并行生成写法，打破串行乒乓）。"""
    require(args.size > 0, "--size 必须为正整数")
    require(args.volume in book.volumes, "卷表中没有指定卷")
    start, end, name = book.volumes[args.volume]
    errors = []
    vol = load_volume(root, args.volume, start, end, name, errors, read_scenes=True, check_dest=False, allow_partial=args.allow_partial)
    if errors:
        raise BatchError(errors)
    require(len(vol.plans) > 0, f"第{args.volume}卷尚无细纲")
    first_todo = vol.start + len(vol.scenes)
    last_plan = vol.start + len(vol.plans) - 1
    if first_todo > last_plan:
        print(f"第{args.volume}卷已有细纲均已写完写法，无需切分。")
        return 0
    prev_vol = load_prev_volume(root, book, args.volume - 1) if first_todo == vol.start else None
    batches = []
    cur = first_todo
    while cur <= last_plan:
        b_end = min(last_plan, cur + args.size - 1)
        body, warn_pre = format_context(book, vol, cur, b_end, prev_vol if cur == vol.start else None)
        if warn_pre:
            print(warn_pre, file=sys.stderr)
        batches.append((cur, b_end, body))
        cur = b_end + 1
    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for idx, (a, b, body) in enumerate(batches, 1):
            fp = out_dir / f"V{args.volume:03d}_B{idx:02d}_{a:04d}-{b:04d}.md"
            atomic_write(fp, body + "\n", ensure_dir=False)
        print(f"已导出 {len(batches)} 个无状态批次至 {out_dir}（覆盖第{first_todo}-{last_plan}章，每批最多 {args.size} 章）")
    else:
        for idx, (a, b, body) in enumerate(batches, 1):
            print(f"=== 批次 {idx}/{len(batches)}（第{a}-{b}章）===\n{body}\n")
    tot_tok = sum(estimate_tokens(b) for _, _, b in batches)
    print(f"无状态切分 {len(batches)} 批，合计 {tot_tok} tokens（可并发执行，完成后运行 seams 校对交界切口）", file=sys.stderr)
    return 0


def cmd_seams(root, book, args):
    """仅提取批次交界处的上下章切口、情绪与入场信息，供单次 LLM 调用完成整卷接缝校验。"""
    require(args.size > 0, "--size 必须为正整数")
    require(args.volume in book.volumes, "卷表中没有指定卷")
    start, end, name = book.volumes[args.volume]
    errors = []
    vol = load_volume(root, args.volume, start, end, name, errors, read_scenes=True, check_dest=False, allow_partial=args.allow_partial)
    if errors:
        raise BatchError(errors)
    seams = []
    k = args.size
    b_ch = vol.start + k - 1
    while b_ch < vol.end:
        nxt = b_ch + 1
        if b_ch in vol.scenes and nxt in vol.scenes:
            p1, s1 = vol.plans[b_ch][1], vol.scenes[b_ch][1]
            p2, s2 = vol.plans[nxt][1], vol.scenes[nxt][1]
            seams.append(
                f"### 接缝 第{b_ch}章 → 第{nxt}章\n"
                f"- 前章结果：{p1['结果']}｜追读：{p1['追读']}\n"
                f"- 前章收束：情绪：{s1['情绪']}｜信息：{s1['信息']}\n"
                f"- 后章衔接：起因：{p2['起因']}｜入场：{s2['入场']}"
            )
        b_ch += k
    if not seams:
        print(f"V{vol.num:03d} 按每批 {k} 章暂无可校对的已写交界接缝。")
        return 0
    out = f"# V{vol.num:03d} 批间切口接缝校验清单（共 {len(seams)} 处）\n\n" + "\n\n".join(seams) + "\n"
    sys.stdout.write(out)
    print(f"提取接缝 {len(seams)} 处，共 {len(out)} 字符 / {estimate_tokens(out)} tokens", file=sys.stderr)
    return 0


def _print_snapshot(book, parsed_vols):
    """从源稿与边界章激活 @ 标签 0-Token 自动推导 ≤10 行续跑状态快照。"""
    active_vol = next((v for v in parsed_vols if len(v.scenes) < v.end - v.start + 1), parsed_vols[-1] if parsed_vols else None)
    if active_vol is None:
        return
    last_done = active_vol.start + len(active_vol.scenes) - 1
    lines = ["--- 自动状态快照（机器真源，免手抄）---"]
    if len(active_vol.plans) < active_vol.end - active_vol.start + 1:
        lines.append(f"当前缺口：V{active_vol.num:03d} 补第{active_vol.start + len(active_vol.plans)}章细纲（已有细纲 {len(active_vol.plans)}/{active_vol.end - active_vol.start + 1}）")
    elif len(active_vol.scenes) < len(active_vol.plans):
        lines.append(f"当前缺口：V{active_vol.num:03d} 补第{active_vol.start + len(active_vol.scenes)}章写法（已有写法 {len(active_vol.scenes)}/{len(active_vol.plans)}）")
    else:
        lines.append(f"当前缺口：V{active_vol.num:03d} 已齐备（{active_vol.start}-{active_vol.end}）")
    if last_done >= active_vol.start and last_done in active_vol.plans:
        facts = chapter_facts(book.notes, active_vol.notes, last_done)
        states = [f"[{k}]{v}" for k, v in facts.items() if STATE_TAG.match(k) or VOICE_TAG.match(k)]
        if states:
            lines.append(f"第{last_done}章活跃状态：" + "；".join(states[:6]) + (f"（共{len(states)}项）" if len(states) > 6 else ""))
        lp = active_vol.plans[last_done][1]
        lines.append(f"上章锚点（第{last_done}章）：结果：{lp['结果']}｜追读：{lp['追读']}")
    print("\n".join(lines))


def cmd_pack(root, book, span, encoding_name):
    """纯内存按需渲染单章或同卷多章写作包（零磁盘写入，不扫写作包目录）。"""
    first, last = span
    chosen = [(v, row) for v, row in book.volumes.items() if row[0] <= first <= last <= row[1]]
    require(chosen, "请选择同卷内有效的起止章号")
    v, (start, end, name) = chosen[0]
    errors = []
    vol = load_volume(root, v, start, end, name, errors, read_scenes=True, check_dest=False)
    if errors:
        raise BatchError(errors)
    require(last in vol.plans, f"细纲尚未写到第{last}章")
    require(last in vol.scenes, f"写法尚未写到第{last}章")
    encoder = load_encoder(encoding_name)
    b_map = book.notes.materialize_range(first, last)
    v_map = vol.notes.materialize_range(first, last)
    chunks, total_chars, total_toks = [], 0, 0
    for n in range(first, last + 1):
        facts = {**b_map.get(n, {}), **v_map.get(n, {})}
        data, blen = render(book.title, vol.num, vol.name, n, vol.plans[n], vol.scenes[n], facts)
        chunks.append(data)
        total_chars += blen
        if encoder:
            total_toks += len(encoder.encode_ordinary(data))
    sys.stdout.write("\n".join(chunks) if len(chunks) > 1 else chunks[0])
    tok_line = f"\n{encoder.name} 渲染 {total_toks} tokens" if encoder else ""
    print(f"按需渲染 {len(chunks)} 包，正文 {total_chars} 字符{tok_line}", file=sys.stderr)
    return 0


_MARKER_STATS = _token_stats(marker(""))
_HEAD_APPLICABLE_STATS = _token_stats("## 本章适用\n")
_HEAD_PLOT_STATS = _token_stats("\n## 剧情\n")
_HEAD_SCENE_STATS = _token_stats("\n## 落笔\n")
_HEAD_CHECK_STATS = _token_stats("\n## 成文自检\n")


def _add_stats(a, b):
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2], a[3] + b[3], a[4] + b[4])


def cmd_metrics(book, parsed_vols, args, encoder):
    """客观计量源稿与成品包体积、复用放大倍数及 @ 公共事实占比。"""
    tok = (lambda s: len(encoder.encode_ordinary(s))) if encoder else estimate_tokens
    print(f"=== Token 与膨胀诊断（计量模式：{f'{encoder.name} 精确计数' if encoder else '离线估算（精确计数请加 --encoding）'}）===")
    if args.with_skill:
        _print_skill_metrics(tok)
    pc = ptok = sc_c = sc_tok = pk_c = pk_bc = pk_tok = pk_n = 0
    fratios, fat_ch, tag_c, long_ch = [], [], {}, []
    clean_title = book.title.strip("《》") or book.title
    fact_stat_cache = {}
    check_stat_cache = {}
    marker_len = len(marker(""))
    for vol in parsed_vols:
        pc, ptok = pc + len(vol.plan_text), ptok + tok(vol.plan_text)
        sc_c, sc_tok = sc_c + len(vol.scene_text), sc_tok + tok(vol.scene_text)
        if encoder is not None:
            for n, facts, data, blen, too_long in iter_packages(book, vol, args.warn_chars):
                pk_n, pk_c, pk_bc, pk_tok = pk_n + 1, pk_c + len(data), pk_bc + blen, pk_tok + tok(data)
                if too_long:
                    long_ch.append(n)
                base_c = extra_c = 0
                sizes = {}
                for k, val in facts.items():
                    if CHECK_TAG.match(k):
                        continue
                    fl = len(f"- {k}：{val}\n")
                    if BASE_TAG.match(k):
                        base_c += fl
                    else:
                        extra_c += fl
                        sizes[k] = fl
                ext_r = extra_c / blen if blen else 0.0
                fratios.append((ext_r, extra_c, n, (base_c + extra_c) / blen if blen else 0.0, base_c / blen if blen else 0.0))
                if ext_r > 0.45 and extra_c > 450:
                    fat_ch.append(n)
                    for k, length in sizes.items():
                        tag_c[k] = tag_c.get(k, 0) + length
            continue

        # 离线估算快路径：缓存每条 @ 事实的严格可加五元组，免去上千次重复正则扫描
        b_map = book.notes.materialize_range(vol.start, vol.end) if isinstance(book.notes, NoteStore) else book.notes
        v_map = vol.notes.materialize_range(vol.start, vol.end) if isinstance(vol.notes, NoteStore) else vol.notes
        vol_prefix = f"# 《{clean_title}》第{vol.num}卷 {vol.name} · 第"
        vol_prefix_stats = _token_stats(vol_prefix)
        for n, scene in vol.scenes.items():
            plan = vol.plans[n]
            facts = {**b_map.get(n, {}), **v_map.get(n, {})}
            # 1. 头部 + 标题行（末尾带 \n\n）
            title_tail = f"{n}章 {plan[0]}\n\n"
            st = _add_stats(_MARKER_STATS, _add_stats(vol_prefix_stats, _token_stats(title_tail)))
            # 2. 本章适用 & 成文自检（命中缓存 O(1)）
            base_c = extra_c = 0
            sizes = {}
            has_body_facts = False
            has_checks = False
            check_st = (0, 0, 0, 0, 0)
            for k, val in facts.items():
                if CHECK_TAG.match(k):
                    has_checks = True
                    cs = check_stat_cache.get(val)
                    if cs is None:
                        cs = _token_stats(f"- [ ] {val}\n")
                        check_stat_cache[val] = cs
                    check_st = _add_stats(check_st, cs)
                    continue
                if not has_body_facts:
                    has_body_facts = True
                    st = _add_stats(st, _HEAD_APPLICABLE_STATS)
                ck = (k, val)
                fs = fact_stat_cache.get(ck)
                if fs is None:
                    line_s = f"- {k}：{val}\n"
                    fs = (_token_stats(line_s), len(line_s), bool(BASE_TAG.match(k)))
                    fact_stat_cache[ck] = fs
                st = _add_stats(st, fs[0])
                if fs[2]:
                    base_c += fs[1]
                else:
                    extra_c += fs[1]
                    sizes[k] = fs[1]
            # 3. 剧情与落笔
            if has_body_facts:
                st = _add_stats(st, _HEAD_PLOT_STATS)
            else:
                st = _add_stats(st, (0, 0, 0, 0, -1))  # 无 ## 本章适用 时前文已有 \n\n，补齐 ## 剧情\n 少 1 个 \n
                st = _add_stats(st, _HEAD_PLOT_STATS)
            plot_txt = "".join(f"- {k}：{plan[1][k]}\n" for k in PLAN)
            scene_txt = "".join(f"- {k}：{scene[1][k]}\n" for k in SCENE)
            st = _add_stats(st, _token_stats(plot_txt))
            st = _add_stats(st, _HEAD_SCENE_STATS)
            st = _add_stats(st, _token_stats(scene_txt))
            if has_checks:
                st = _add_stats(st, _HEAD_CHECK_STATS)
                st = _add_stats(st, check_st)
            total_len = st[4]
            blen = total_len - marker_len
            pk_n, pk_c, pk_bc, pk_tok = pk_n + 1, pk_c + total_len, pk_bc + blen, pk_tok + _tokens_from_stats(st)
            if 0 < args.warn_chars < blen:
                long_ch.append(n)
            ext_r = extra_c / blen if blen else 0.0
            fratios.append((ext_r, extra_c, n, (base_c + extra_c) / blen if blen else 0.0, base_c / blen if blen else 0.0))
            if ext_r > 0.45 and extra_c > 450:
                fat_ch.append(n)
                for k, length in sizes.items():
                    tag_c[k] = tag_c.get(k, 0) + length
    amp = f"{pk_bc / (pc + sc_c):.2f}x" if (pc + sc_c) and pk_n else "N/A"
    print(f"源稿体积（不含质检、进度及模型调用）：全书 {len(book.text)} 字/{tok(book.text)} tok，细纲 {pc} 字/{ptok} tok，写法 {sc_c} 字/{sc_tok} tok\n"
          f"成品包（{pk_n} 包）：正文 {pk_bc} 字（含头 {pk_c} 字）/{pk_tok} tok，复用放大倍数 {amp}（包正文字符 / 细纲与写法字符）")
    if long_ch:
        print(f"超长提醒：{len(long_ch)} 包超过 {args.warn_chars} 字符，前十章号 {long_ch[:10]}")
    if fratios:
        max_er, max_ec, max_n, _, _ = max(fratios)
        avg = lambda idx: sum(x[idx] for x in fratios) / len(fratios)
        print(f"@ 公共事实占比：总均值 {avg(3):.1%}（文风/声纹基座 {avg(4):.1%}，其余设定 {avg(0):.1%}），设定峰值 {max_er:.1%}（第{max_n}章，{max_ec} 字符）")
        if fat_ch:
            top3 = "、".join(f"[{k}]({c}字)" for k, c in sorted(tag_c.items(), key=lambda x: -x[1])[:3])
            print(f"@ 设定倾倒过肥告警：{len(fat_ch)} 包超标（非文风/声纹 >45% 且 >450 字），前十章 {fat_ch[:10]}；提示章中占用最多的 3 个标签：{top3}")
    return 0


def _load_cache(root):
    p = root / CACHE_FILE
    try:
        raw = json.loads(p.read_bytes().decode("utf-8"))
        if isinstance(raw, dict) and raw.get("v") == CACHE_VERSION and isinstance(raw.get("vols"), dict):
            return raw
    except (OSError, ValueError, UnicodeDecodeError):
        pass
    return {"v": CACHE_VERSION, "vols": {}}


def _save_cache(root, cache):
    try:
        atomic_write(root / CACHE_FILE, json.dumps(cache, ensure_ascii=False, separators=(",", ":")), ensure_dir=False)
    except OSError:
        pass


def _volume_src_sig(book, vol):
    h = hashlib.sha256()
    h.update(f"{book.title}\0{vol.num}\0{vol.start}\0{vol.end}\0{vol.name}\n".encode("utf-8"))
    h.update((book.notes.digest_range(vol.start, vol.end) if isinstance(book.notes, NoteStore) else "").encode("ascii"))
    h.update(vol.plan_text.encode("utf-8"))
    h.update(b"\0")
    h.update(vol.scene_text.encode("utf-8"))
    return h.hexdigest()


def _inspect_package(path, data):
    if not (path.exists() or path.is_symlink()):
        return "write"
    old = (t.rstrip("\n") + "\n" if (t := read_text(path)) else t) if path.is_file() else None
    if old == data:
        return "synced"
    return "conflict" if old is None or marker(old.partition("\n")[2]).rstrip() != old.partition("\n")[0] else "write"


VolumeScan = namedtuple("VolumeScan", "writes conflicts extra long_ch tokens synced chars src_sig pkg_lens")


def _scan_volume(root, book, vol, warn_chars, encoder, cached_vol=None):
    dest = root / f"V{vol.num:03d}" / "写作包"
    src_sig = _volume_src_sig(book, vol)
    # 增量快路径：源稿未变 + 无 --encoding + 目录存在 -> 单次 os.scandir 零读盘核验 mtime/size
    if encoder is None and cached_vol and cached_vol.get("sig") == src_sig and dest.is_dir():
        cfiles = cached_vol.get("files") or {}
        if len(cfiles) == len(vol.scenes):
            disk_entries = {}
            extra = []
            fast_ok = True
            for entry in os.scandir(dest):
                if not entry.name.endswith(".md"):
                    continue
                if entry.name not in cfiles:
                    extra.append(str(dest / entry.name))
                    continue
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    fast_ok = False
                    break
                st = entry.stat(follow_symlinks=False)
                rec = cfiles[entry.name]
                if st.st_mtime_ns != rec[0] or st.st_size != rec[1]:
                    fast_ok = False
                    break
                disk_entries[entry.name] = rec[2]
            if fast_ok and len(disk_entries) == len(cfiles):
                extra.sort()
                long_ch = [n for n in vol.scenes if 0 < warn_chars < disk_entries[f"第{n:04d}章.md"]]
                total_chars = sum(disk_entries.values())
                return VolumeScan([], [], extra, long_ch, [], len(vol.scenes), total_chars, src_sig, disk_entries)

    expected, synced, count = set(), 0, 0
    writes, conflicts, long_ch, tokens = [], [], [], []
    pkg_lens = {}
    for n, _, data, length, too_long in iter_packages(book, vol, warn_chars):
        name_md = f"第{n:04d}章.md"
        path = dest / name_md
        expected.add(name_md)
        pkg_lens[name_md] = length
        count += length
        if encoder:
            tokens.append(len(encoder.encode_ordinary(data)))
        if too_long:
            long_ch.append(n)
        state = _inspect_package(path, data)
        if state == "synced":
            synced += 1
        elif state == "conflict":
            conflicts.append(str(path))
        else:
            writes.append((path, data))
    extra = (
        sorted(str(dest / e.name) for e in os.scandir(dest) if e.name.endswith(".md") and e.name not in expected)
        if dest.is_dir() else []
    )
    return VolumeScan(writes, conflicts, extra, long_ch, tokens, synced, count, src_sig, pkg_lens)


def _find_unplanned_extra(root, volumes):
    planned = {f"V{v:03d}" for v in volumes}
    return [
        str(p) for d in sorted(root.iterdir())
        if d.is_dir() and re.fullmatch(r"V\d{3,}", d.name, re.ASCII) and d.name not in planned and (d / "写作包").is_dir()
        for p in sorted((d / "写作包").glob("*.md"))
    ]


def _emit_next_context(root, book, parsed_vols, next_n, ready, total, extra, encoder):
    print("\n--- 下一批 context ---")
    nxt = next((vol for vol in parsed_vols if len(vol.scenes) < len(vol.plans)), None)
    if nxt is not None:
        first = nxt.start + len(nxt.scenes)
        last = min(nxt.start + len(nxt.plans) - 1, first + next_n - 1)
        prev_vol = None
        if first == nxt.start and (nxt.num - 1) in book.volumes:
            prev_vol = {vol.num: vol for vol in parsed_vols}.get(nxt.num - 1) or load_prev_volume(root, book, nxt.num - 1)
        emit_context(book, nxt, first, last, prev_vol, encoder)
    elif ready == total and not extra:
        print("目标范围写法已全部齐备，可运行 check 验收。")
    else:
        gap = next(((v.num, v.start + len(v.plans)) for v in parsed_vols if len(v.plans) < v.end - v.start + 1), None)
        print(f"已有细纲均已写完写法，请先补 V{gap[0]:03d} 第{gap[1]}章细纲。" if gap else "暂无待写章节。")


def cmd_sync(root, book, parsed_vols, args, encoder):
    cache = _load_cache(root)
    cvols = cache["vols"]
    scans = [_scan_volume(root, book, v, args.warn_chars, encoder, cvols.get(str(v.num))) for v in parsed_vols]
    writes = [item for scan in scans for item in scan.writes]
    conflicts = [path for scan in scans for path in scan.conflicts]
    extra = [path for scan in scans for path in scan.extra]
    long_ch = [n for scan in scans for n in scan.long_ch]
    tokens = [t for scan in scans for t in scan.tokens]
    total = sum(v.end - v.start + 1 for v in parsed_vols)
    plan_total = sum(len(v.plans) for v in parsed_vols)
    scene_total = sum(len(v.scenes) for v in parsed_vols)
    ready = sum(scan.synced for scan in scans)
    count = sum(scan.chars for scan in scans)
    if args.volume is None:
        extra.extend(_find_unplanned_extra(root, book.volumes))
    do_build = args.action == "build" and not conflicts
    if do_build:
        ensured_dirs = set()
        for path, data in writes:
            parent = path.parent
            if parent not in ensured_dirs:
                parent.mkdir(parents=True, exist_ok=True)
                ensured_dirs.add(parent)
            atomic_write(path, data, ensure_dir=False)
        ready += len(writes)
        # 无冲突落盘成功后，仅更新本次涉及卷的增量缓存
        cache_dirty = False
        for vol, scan in zip(parsed_vols, scans):
            vkey = str(vol.num)
            if scan.writes or cvols.get(vkey, {}).get("sig") != scan.src_sig:
                dest = root / f"V{vol.num:03d}" / "写作包"
                files_meta = {}
                if dest.is_dir() and scan.pkg_lens:
                    for entry in os.scandir(dest):
                        if entry.name in scan.pkg_lens and not entry.is_symlink() and entry.is_file(follow_symlinks=False):
                            st = entry.stat(follow_symlinks=False)
                            files_meta[entry.name] = [st.st_mtime_ns, st.st_size, scan.pkg_lens[entry.name]]
                cvols[vkey] = {"sig": scan.src_sig, "files": files_meta}
                cache_dirty = True
        if cache_dirty:
            _save_cache(root, cache)
    elif args.action == "build" and conflicts:
        print(f"存在 {len(conflicts)} 个冲突文件，本次 build 已中止（写入 0）")
    next_n = getattr(args, "next", None)
    for vol, scan in zip(parsed_vols, scans):
        size = vol.end - vol.start + 1
        plans, scenes = len(vol.plans), len(vol.scenes)
        synced = scenes if do_build else scan.synced
        if scan.conflicts:
            hint = "有冲突"
        elif scan.extra:
            hint = "有多余文件"
        elif plans < size:
            hint = f"补第{vol.start + plans}章细纲"
        elif scenes < size:
            hint = f"补第{vol.start + scenes}章写法"
        else:
            hint = "待同步" if synced < size else "齐备"
        if not (next_n and hint == "齐备"):
            print(f"V{vol.num:03d} 计划{size} 细纲{plans} 写法{scenes} 同步{synced} {hint}")
    print(f"写作包同步 {ready}/{total}，缺细纲 {total - plan_total}，缺写法 {total - scene_total}，"
          f"冲突 {len(conflicts)}，{'写入' if do_build else '待组装或更新'} {len(writes)}，现有包正文预计 {count} 字符")
    if tokens:
        print(f"{encoder.name} 预计成品 {len(tokens)} 包，合计 {sum(tokens)} tokens，单包最大 {max(tokens)} tokens")
    if long_ch:
        print(f"{len(long_ch)} 包超过 {args.warn_chars} 字符，前十个章号 {long_ch[:10]}")
    for label, items in (("人工修改或同名文件，已保护", conflicts), ("计划外文件", extra)):
        if items:
            print(f"{label} {len(items)} 个{'（仅列前10项）' if len(items) > 10 else ''}：{'、'.join(items[:10])}", file=sys.stderr)
    if do_build and next_n:
        _emit_next_context(root, book, parsed_vols, next_n, ready, total, extra, encoder)
    if args.action == "status":
        if getattr(args, "snapshot", False):
            _print_snapshot(book, parsed_vols)
        return 0
    if conflicts or extra:
        return 1
    if args.action == "check":
        return 1 if ((scene_total == 0 or ready != scene_total) if args.allow_partial else (ready != total)) else 0
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    enc_help = "可选 tiktoken 编码名，如 o200k_base，首次可能下载词表"

    def add_common(p):
        p.add_argument("--volume", type=int)
        p.add_argument("--allow-partial", action="store_true")
        p.add_argument("--warn-chars", type=int, default=DEFAULT_WARN_CHARS)
        p.add_argument("--encoding", help=enc_help)

    p_st = sub.add_parser("status", help="查看进度、冲突与多余文件（不写盘）")
    add_common(p_st)
    p_st.add_argument("--snapshot", action="store_true", help="附加输出 0-Token 自动推导的续跑状态快照")
    p_ctx = sub.add_parser("context", help="按批提取细纲、公共资料与上章衔接")
    p_ctx.add_argument("--chapters", type=int, nargs=2, required=True, metavar=("FIRST", "LAST"))
    p_ctx.add_argument("--encoding", help=enc_help)
    p_pack = sub.add_parser("pack", help="纯内存按需渲染单章或多章写作包（零磁盘写入）")
    p_pack.add_argument("--chapters", type=int, nargs=2, required=True, metavar=("FIRST", "LAST"))
    p_pack.add_argument("--encoding", help=enc_help)
    p_bld = sub.add_parser("build", help="组装或更新写作包，逐文件原子替换")
    add_common(p_bld)
    p_bld.add_argument("--next", type=int, default=None, help="build 成功后顺带输出下一批最多 N 章的 context")
    add_common(sub.add_parser("check", help="严格验收写作包完整性与同步状态"))
    p_met = sub.add_parser("metrics", help="统计源稿/成品包体积与 @ 公共事实占比")
    add_common(p_met)
    p_met.add_argument("--with-skill", action="store_true", help="metrics 时附带统计静态 Skill Prompt 体积")
    p_aud = sub.add_parser("audit", help="0-Token 确定性静态硬账审计（声纹/回流/断档/撞名/密度）")
    p_aud.add_argument("--volume", type=int)
    p_aud.add_argument("--allow-partial", action="store_true")
    p_chk = sub.add_parser("checklist", help="按成熟度、平台与题材动态切片输出精简检查单")
    p_chk.add_argument("--stage", choices=("brain", "coarse", "full"), default="full")
    p_chk.add_argument("--platform", choices=("fanqie", "qidian", "both"), default="both")
    p_chk.add_argument("--genre", default="", help="逗号分隔题材关键词，如 系统,玄幻")
    p_spl = sub.add_parser("split", help="将整卷待写章切分为无状态并发批次（打破串行乒乓）")
    p_spl.add_argument("--volume", type=int, required=True)
    p_spl.add_argument("--size", type=int, default=10)
    p_spl.add_argument("--allow-partial", action="store_true")
    p_spl.add_argument("--out-dir", help="可选：将各无状态批次写入指定目录供并发 Worker 读取")
    p_sm = sub.add_parser("seams", help="提取批间交界切口清单，供单次 LLM 调用完成接缝校验")
    p_sm.add_argument("--volume", type=int, required=True)
    p_sm.add_argument("--size", type=int, default=10)
    p_sm.add_argument("--allow-partial", action="store_true")
    return parser


def validate_args(args):
    if args.action in ("context", "pack"):
        require(0 < args.chapters[0] <= args.chapters[1], "请选择同卷内有效的起止章号")
    elif args.action in ("audit", "checklist"):
        return
    elif args.action in ("split", "seams"):
        require(args.size > 0, "--size 必须为正整数")
    else:
        require(args.warn_chars >= 0, "--warn-chars 不可为负")
        if args.action == "build":
            require(args.next is None or args.next > 0, "--next 必须为正整数")


def dispatch(args):
    validate_args(args)
    if args.action == "checklist":
        return cmd_checklist(args)
    errors = []
    book = load_book(args.project, errors)
    if args.action == "context":
        if errors:
            raise BatchError(errors)
        return cmd_context(args.project, book, args.chapters, args.encoding)
    if args.action == "pack":
        if errors:
            raise BatchError(errors)
        return cmd_pack(args.project, book, args.chapters, args.encoding)
    if args.action == "split":
        if errors:
            raise BatchError(errors)
        return cmd_split(args.project, book, args)
    if args.action == "seams":
        if errors:
            raise BatchError(errors)
        return cmd_seams(args.project, book, args)
    require(args.volume is None or args.volume in book.volumes, "卷表中没有指定卷")
    parsed_vols = [
        load_volume(args.project, v, start, end, name, errors, allow_partial=args.allow_partial)
        for v, (start, end, name) in book.volumes.items()
        if args.volume is None or v == args.volume
    ]
    if errors:
        raise BatchError(errors)
    if args.action == "audit":
        return cmd_audit(book, parsed_vols, args)
    encoder = load_encoder(args.encoding)
    return cmd_metrics(book, parsed_vols, args, encoder) if args.action == "metrics" else cmd_sync(args.project, book, parsed_vols, args, encoder)


def main(argv=None):
    try:
        return dispatch(build_parser().parse_args(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 2)
    except BatchError as err:
        if len(err.errors) == 1:
            msg = f"无法组装：{err.errors[0]}"
        else:
            suffix = f"（展示前 {ERR_LIMIT} 处）" if len(err.errors) > ERR_LIMIT else ""
            msg = f"无法组装，共发现 {len(err.errors)} 处错误{suffix}：\n" + "\n".join(f"{i}. {e}" for i, e in enumerate(err.errors[:ERR_LIMIT], 1))
        print(msg, file=sys.stderr)
        return 2
    except (OSError, ValueError) as err:
        print(f"无法组装：{err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
