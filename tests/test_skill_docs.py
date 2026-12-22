"""Skill 文档硬契约、CLI 双向对齐、范例可执行性与静态 Prompt 计量测试。"""
import contextlib
import importlib.util
import io
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
ASSEMBLE_PATH = SCRIPTS_DIR / "assemble.py"
SKILL_MD = ROOT / "SKILL.md"
OPENAI_YAML = ROOT / "agents" / "openai.yaml"
REF_DIR = ROOT / "references"

CANONICAL_NAMES = {
    "references/audit.md": "质检方法",
    "references/checks.md": "检查表",
    "references/plan.md": "规划与写作包",
    "references/build.md": "本地组装说明",
}

PROMPT_MDS = [SKILL_MD, *(ROOT / name for name in CANONICAL_NAMES)]

COMMON_FLAGS = {"--volume", "--allow-partial", "--warn-chars", "--encoding"}
SUBCOMMAND_FLAGS = {
    "status": COMMON_FLAGS | {"--snapshot"},
    "context": {"--chapters", "--encoding"},
    "pack": {"--chapters", "--encoding"},
    "build": COMMON_FLAGS | {"--next"},
    "check": COMMON_FLAGS,
    "metrics": COMMON_FLAGS | {"--with-skill"},
    "audit": {"--volume", "--allow-partial"},
    "checklist": {"--stage", "--platform", "--genre"},
    "split": {"--volume", "--size", "--allow-partial", "--out-dir"},
    "seams": {"--volume", "--size", "--allow-partial"},
}


_ASSEMBLE_MOD = None


def load_assemble_module():
    global _ASSEMBLE_MOD
    if _ASSEMBLE_MOD is None:
        spec = importlib.util.spec_from_file_location("assemble", ASSEMBLE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _ASSEMBLE_MOD = module
    return _ASSEMBLE_MOD


def iter_outside_fences(lines):
    """逐行迭代围栏代码块之外的内容，返回 (行号, 原始行)。"""
    in_fence = False
    for idx, line in enumerate(lines, 1):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            yield idx, line


def extract_fenced_blocks(text, lang=None):
    """按出现顺序抽取围栏代码块内容列表。"""
    blocks = []
    in_fence = False
    cur_lang = ""
    buf = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            if not in_fence:
                in_fence = True
                cur_lang = stripped[3:].strip()
                buf = []
            else:
                if lang is None or cur_lang == lang:
                    blocks.append("\n".join(buf) + "\n")
                in_fence = False
                cur_lang = ""
                buf = []
        elif in_fence:
            buf.append(line)
    return blocks


def extract_cli_flags(help_text):
    """从 argparse --help 输出的选项列提取所有长参数（排除 --help）。"""
    flags = set(
        re.findall(r"^\s{1,4}(?:-[A-Za-z],\s*)?(--[a-z][a-z0-9-]*)", help_text, flags=re.M)
    )
    flags.discard("--help")
    return flags


def run_assemble(project_dir, *cli_args):
    mod = load_assemble_module()
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = mod.main([str(project_dir), *cli_args])
    return SimpleNamespace(returncode=rc, stdout=out.getvalue(), stderr=err.getvalue())


class TestSkillDocsContract(unittest.TestCase):
    def test_frontmatter_and_openai_yaml(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        m = re.match(r"^---\n(.*?)\n---\n", text, flags=re.S)
        self.assertIsNotNone(m, "SKILL.md 缺少合法 YAML frontmatter")
        fm_lines = [l for l in m.group(1).splitlines() if l.strip()]
        kv = {}
        for line in fm_lines:
            k, sep, v = line.partition(":")
            self.assertEqual(sep, ":", f"frontmatter 行格式非法: {line}")
            kv[k.strip()] = v.strip()
        self.assertEqual(set(kv.keys()), {"name", "description"})
        self.assertEqual(kv["name"], ROOT.name, "frontmatter name 须与技能目录名严格一致")
        self.assertRegex(kv["name"], r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        self.assertIn("不触发", kv["description"], "description 须声明显式负向边界")
        self.assertLessEqual(len(kv["description"]), 260, "description 超过 260 字符上限")

        oy_raw = OPENAI_YAML.read_bytes()
        self.assertFalse(oy_raw.startswith(b"\xef\xbb\xbf"), "openai.yaml 不得含 UTF-8 BOM")
        self.assertNotIn(b"\r", oy_raw, "openai.yaml 须使用 LF 换行")
        self.assertTrue(oy_raw.endswith(b"\n"), "openai.yaml 须以换行结尾")
        oy_lines = oy_raw.decode("utf-8").splitlines()
        self.assertEqual(len(oy_lines), 4, "agents/openai.yaml 须保持 4 行")
        self.assertEqual(oy_lines[0], "interface:")
        joined = "\n".join(oy_lines)
        for key in ("display_name:", "short_description:", "default_prompt:"):
            self.assertIn(key, joined)
        self.assertIn(f"${kv['name']}", joined, "default_prompt 须与 SKILL.md name 一致")

    def test_markdown_structure_and_hygiene(self):
        cn_numbered_h2 = re.compile(r"^## [一二三四五六七八九十]+、")
        bold_period_item = re.compile(r"^\s*[-*]\s+\*\*[^*]+\*\*。")
        for path in PROMPT_MDS:
            raw = path.read_bytes()
            rel = path.relative_to(ROOT)
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{rel} 含 UTF-8 BOM")
            self.assertNotIn(b"\r", raw, f"{rel} 含 CRLF/CR 换行")
            self.assertTrue(raw.endswith(b"\n"), f"{rel} 末尾缺少换行")
            self.assertFalse(raw.endswith(b"\n\n"), f"{rel} 末尾含多余空行")

            text = raw.decode("utf-8")
            lines = text.splitlines()
            for idx, line in enumerate(lines, 1):
                self.assertEqual(line, line.rstrip(" \t"), f"{rel}:{idx} 含尾随空格")

            # 围栏成对闭合且全部显式带语言标识
            in_fence = False
            for idx, line in enumerate(lines, 1):
                stripped = line.strip()
                if stripped.startswith("```"):
                    if not in_fence:
                        lang = stripped[3:].strip()
                        self.assertTrue(lang, f"{rel}:{idx} 围栏代码块缺少显式语言标识")
                        in_fence = True
                    else:
                        self.assertEqual(stripped, "```", f"{rel}:{idx} 闭合围栏不应附带多余文本")
                        in_fence = False
            self.assertFalse(in_fence, f"{rel} 存在未闭合的围栏代码块")

            # 围栏外标题层级、无中文编号、列表标点、表格列数校验
            h1_count = 0
            prev_level = 0
            table_cols = None
            for idx, line in iter_outside_fences(lines):
                hm = re.match(r"^(#{1,6})\s+\S", line)
                if hm:
                    level = len(hm.group(1))
                    if level == 1:
                        h1_count += 1
                    if prev_level > 0:
                        self.assertLessEqual(
                            level,
                            prev_level + 1,
                            f"{rel}:{idx} 标题层级跳级（从 H{prev_level} 跳至 H{level}）",
                        )
                    prev_level = level
                    self.assertIsNone(
                        cn_numbered_h2.match(line),
                        f"{rel}:{idx} 二级标题禁用中文序号: {line}",
                    )

                self.assertIsNone(
                    bold_period_item.match(line),
                    f"{rel}:{idx} 列表加粗小标题须统一使用全角冒号而非句号: {line}",
                )

                stripped = line.strip()
                if stripped.startswith("|") and stripped.endswith("|"):
                    cols = len(stripped.strip("|").split("|"))
                    if table_cols is None:
                        table_cols = cols
                    else:
                        self.assertEqual(cols, table_cols, f"{rel}:{idx} 表格列数不一致")
                else:
                    table_cols = None

            self.assertEqual(h1_count, 1, f"{rel} 须有且仅有 1 个顶层 # 标题")

    def test_links_and_canonical_aliases(self):
        link_re = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
        heading_cache = {}

        def file_headings(target_path):
            if target_path not in heading_cache:
                hs = set()
                for _, line in iter_outside_fences(target_path.read_text(encoding="utf-8").splitlines()):
                    hm = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
                    if hm:
                        hs.add(hm.group(1))
                heading_cache[target_path] = hs
            return heading_cache[target_path]

        for path in PROMPT_MDS:
            rel = path.relative_to(ROOT)
            lines = path.read_text(encoding="utf-8").splitlines()
            for idx, line in iter_outside_fences(lines):
                for label, raw_target in link_re.findall(line):
                    if raw_target.startswith(("http://", "https://", "file://", "#")):
                        continue
                    file_part, _, anchor = raw_target.partition("#")
                    target_path = (path.parent / file_part).resolve()
                    self.assertTrue(
                        target_path.exists(),
                        f"{rel}:{idx} 相对链接目标不存在: {raw_target}",
                    )
                    if anchor:
                        self.assertIn(
                            anchor,
                            file_headings(target_path),
                            f"{rel}:{idx} 链接锚点 #{anchor} 在 {target_path.name} 中不存在",
                        )
                    target_rel = target_path.relative_to(ROOT).as_posix()
                    if target_rel in CANONICAL_NAMES:
                        self.assertEqual(
                            label,
                            CANONICAL_NAMES[target_rel],
                            f"{rel}:{idx} 链接别名不规范：应为 [{CANONICAL_NAMES[target_rel]}]，实际为 [{label}]",
                        )

    def test_cli_and_routing_contract_sync(self):
        # 1. SKILL.md 按需加载路由表覆盖磁盘全部 references/*.md
        skill_text = SKILL_MD.read_text(encoding="utf-8")
        table_lines = [l for l in skill_text.splitlines() if l.strip().startswith("|")]
        table_blob = "\n".join(table_lines)
        disk_refs = sorted(p.relative_to(ROOT).as_posix() for p in REF_DIR.glob("*.md"))
        for ref_rel in disk_refs:
            self.assertIn(f"({ref_rel})", table_blob, f"SKILL.md 按需加载路由表漏列 {ref_rel}")

        # 2. assemble.py 顶层 --help 与 references/build.md 子命令及废弃参数对齐
        help_out = load_assemble_module().build_parser().format_help()
        build_text = (REF_DIR / "build.md").read_text(encoding="utf-8")

        self.assertNotIn("--batch-size", help_out, "assemble.py --help 不应再包含已废弃的 --batch-size")
        self.assertNotIn("--batch-size", build_text, "references/build.md 不应再包含已废弃的 --batch-size")

        for action, expected_flags in SUBCOMMAND_FLAGS.items():
            self.assertIn(action, help_out, f"assemble.py --help 缺少子命令 {action}")

            # 3. 独立接口清单防止实现和说明同时误删参数。只解析说明行的参数区。
            sub_res = run_assemble(".", action, "--help")
            self.assertEqual(sub_res.returncode, 0, sub_res.stderr)
            self.assertEqual(extract_cli_flags(sub_res.stdout), expected_flags, action)
            prefix = f"- **`{action}`**"
            lines = [line for line in build_text.splitlines() if line.startswith(prefix)]
            self.assertEqual(len(lines), 1, f"{action} 应有一行命令参数说明")
            documented = set(re.findall(r"--[a-z][a-z0-9-]*", lines[0].partition(" — ")[0]))
            self.assertEqual(documented, expected_flags, action)

        # 4. DEFAULT_WARN_CHARS == 0 与 build.md 同步注明
        assemble = load_assemble_module()
        self.assertTrue(hasattr(assemble, "DEFAULT_WARN_CHARS"), "assemble.py 缺少 DEFAULT_WARN_CHARS 常量")
        self.assertEqual(assemble.DEFAULT_WARN_CHARS, 0, "DEFAULT_WARN_CHARS 须为 0（默认不限写作包字符）")
        self.assertIn(
            "默认 **`0`**",
            build_text,
            "references/build.md 须同步标注 --warn-chars 默认为 0",
        )

    def test_plan_examples_run_in_assemble(self):
        plan_text = (REF_DIR / "plan.md").read_text(encoding="utf-8")
        blocks = extract_fenced_blocks(plan_text, lang="markdown")
        self.assertEqual(
            len(blocks),
            5,
            f"plan.md 应含 5 段 markdown 范例代码块（《潮痕》3段 + 番茄微例2段），实际 {len(blocks)}",
        )
        chaohen_book, chaohen_plan, chaohen_scene, fq_plan, fq_scene = blocks

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 范例 1：《潮痕》（默认无 [自检]，不渲染 ## 成文自检）
            p1 = root / "chaohen"
            (p1 / "V001").mkdir(parents=True)
            (p1 / "全书.md").write_text(chaohen_book, encoding="utf-8")
            (p1 / "V001" / "细纲.md").write_text(chaohen_plan, encoding="utf-8")
            (p1 / "V001" / "写法.md").write_text(chaohen_scene, encoding="utf-8")

            for cli in (
                ("status", "--allow-partial"),
                ("context", "--chapters", "1", "1"),
                ("build", "--volume", "1", "--allow-partial"),
                ("check", "--volume", "1", "--allow-partial"),
                ("metrics", "--volume", "1", "--allow-partial"),
            ):
                res = run_assemble(p1, *cli)
                self.assertEqual(res.returncode, 0, f"《潮痕》示例执行 {cli} 失败:\n{res.stdout}\n{res.stderr}")

            pack1_path = p1 / "V001" / "写作包" / "第0001章.md"
            pack1 = pack1_path.read_text(encoding="utf-8")
            self.assertIn("## 本章适用", pack1)
            self.assertIn("声纹-阿宁", pack1)
            self.assertNotIn("## 成文自检", pack1, "无 [自检] 标签时不应追加空洞 ## 成文自检")

            # 显式追加 @1 [自检] 后，应从 ## 本章适用 剥离并归位渲染到文末 ## 成文自检
            custom_check = "核对税票正联背面三道针眼的触感描写"
            chaohen_plan_with_chk = chaohen_plan.replace(
                "\n## 第1章",
                f"\n@1 [自检] {custom_check}\n\n## 第1章",
                1,
            )
            (p1 / "V001" / "细纲.md").write_text(chaohen_plan_with_chk, encoding="utf-8")
            for cli in (
                ("build", "--volume", "1", "--allow-partial"),
                ("check", "--volume", "1", "--allow-partial"),
            ):
                res = run_assemble(p1, *cli)
                self.assertEqual(res.returncode, 0, f"《潮痕》加 [自检] 执行 {cli} 失败:\n{res.stdout}\n{res.stderr}")

            pack1_chk = pack1_path.read_text(encoding="utf-8")
            self.assertIn("## 成文自检", pack1_chk, "显式写 @1 [自检] 时应按需渲染 ## 成文自检")
            before_chk, after_chk = pack1_chk.split("## 成文自检", 1)
            self.assertNotIn(custom_check, before_chk, "[自检] 条目应从 ## 本章适用 剥离")
            self.assertIn(custom_check, after_chk, "[自检] 条目应归位渲染到 ## 成文自检")

            # 范例 2：番茄快节奏对照微例《欠债十倍还》（默认无 [自检] 不渲染，加 [自检-*] 按需渲染）
            p2 = root / "fanqie"
            (p2 / "V001").mkdir(parents=True)
            (p2 / "全书.md").write_text("# 欠债十倍还\n## 第1卷 1-1 欠债十倍还\n", encoding="utf-8")
            (p2 / "V001" / "细纲.md").write_text(fq_plan, encoding="utf-8")
            (p2 / "V001" / "写法.md").write_text(fq_scene, encoding="utf-8")

            for cli in (
                ("status",),
                ("context", "--chapters", "1", "1"),
                ("build", "--volume", "1"),
                ("check",),
                ("metrics",),
            ):
                res = run_assemble(p2, *cli)
                self.assertEqual(res.returncode, 0, f"番茄微例执行 {cli} 失败:\n{res.stdout}\n{res.stderr}")

            pack2_path = p2 / "V001" / "写作包" / "第0001章.md"
            pack2 = pack2_path.read_text(encoding="utf-8")
            self.assertIn("声纹-陈砚", pack2)
            self.assertIn("[A线-陈砚]", pack2)
            self.assertNotIn("## 成文自检", pack2, "番茄微例无 [自检] 时不应追加 ## 成文自检")

            custom_check_sub = "开场三百字内折断笔杆拉爆冲突"
            fq_plan_with_chk = fq_plan.replace(
                "\n## 第1章",
                f"\n@1 [自检-节奏] {custom_check_sub}\n## 第1章",
                1,
            )
            (p2 / "V001" / "细纲.md").write_text(fq_plan_with_chk, encoding="utf-8")
            res = run_assemble(p2, "build", "--volume", "1")
            self.assertEqual(res.returncode, 0, f"番茄微例加 [自检-*] 失败:\n{res.stdout}\n{res.stderr}")
            pack2_chk = pack2_path.read_text(encoding="utf-8")
            self.assertIn("## 成文自检", pack2_chk, "显式写 @1 [自检-*] 时应按需渲染 ## 成文自检")
            before_chk2, after_chk2 = pack2_chk.split("## 成文自检", 1)
            self.assertNotIn(custom_check_sub, before_chk2, "[自检-*] 条目应从 ## 本章适用 剥离")
            self.assertIn(custom_check_sub, after_chk2, "[自检-*] 条目应归位渲染到 ## 成文自检")

    def test_static_prompt_metrics(self):
        assemble = load_assemble_module()
        self.assertTrue(
            hasattr(assemble, "estimate_tokens"),
            "scripts/assemble.py 须导出统一离线估算函数 estimate_tokens(text)",
        )
        for path in PROMPT_MDS:
            text = path.read_text(encoding="utf-8")
            chars = len(text)
            tokens = assemble.estimate_tokens(text)
            self.assertGreater(chars, 0, f"{path.name} 不应为空")
            self.assertGreater(tokens, 0, f"{path.name} estimate_tokens 应为正数")


if __name__ == "__main__":
    unittest.main()
