#!/usr/bin/env python3
"""webnovel-blueprint/scripts/assemble.py 分层标准库单元测试（进程内单测 + 精炼 CLI E2E）。"""
import contextlib
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "assemble.py"
if str(SCRIPT.parent) not in sys.path:
    sys.path.insert(0, str(SCRIPT.parent))

import assemble  # noqa: E402

BASE_BOOK = """# 潮痕
暂拟两卷。
@* [文风] 近距离第三人称。
@1-2, 4 [税票] 正联背面有三道针眼。
## 第1卷 1-3 无船的税
找到代缴人。
## 第2卷 4-6 在册之人
碰到船册。
"""

BASE_V1_PLAN = """# 第1卷 无船的税
入卷时阿宁必须在当天替父亲销掉空船泊位，否则领不回押金。
@1-2 [关系] 周嫂是保人。

## 第1章 多出来的收据
起因：封账锣响前，阿宁去退泊位。
行动：周嫂催按印，阿宁核对存根。
结果：有人代缴税，阿宁拿到正联。
追读：谁替她家交税？

## 第2章 盐行旧账
起因：阿宁拿着正联查代缴人。
行动：去盐行套话，遭伙计驱赶。
结果：得知账房去年换过人。
追读：旧账房去了哪里？

## 第3章 无船之证
起因：阿宁找到旧账房住处。
行动：以旧船号对质，换来半页名录。
结果：发现代缴人是船行东家，自家活计被断。
追读：断了活计后怎么查船册？
"""

BASE_V1_SCENE = """## 第1章
入场：阿宁视角，傍晚税棚。
场面：①塞印泥②念船号。
情绪：先盼后冷。
信息：只见日期船号和印。

## 第2章 盐行旧账
- **入场**：次日清晨盐行门口。
**场面**：盘问伙计被推搡。
- 情绪：憋闷转警惕。
信息：不知新账房背景。

## 第3章
入场：雨夜旧巷木门前。
场面：出示税票换取名录。
情绪：震惊而无退路。
信息：名录只露姓氏。
"""

BASE_V2_PLAN = """# 第2卷 在册之人
因停业只能借工抵债，借此接近封存船册。

## 第4章 借工抵债
起因：活计被断后无米下锅。
行动：阿宁去船行外围揽搬运杂活。
结果：获准进库房清点旧箱。
追读：船册是否藏在库房里？
"""


class _AssembleTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make_project(self, files, name="proj"):
        proj = self.root / name
        proj.mkdir(parents=True, exist_ok=True)
        for rel, content in files.items():
            fp = proj / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                fp.write_bytes(content)
            else:
                fp.write_text(content, encoding="utf-8", newline="\n")
        return proj

    def run_inproc(self, proj, *args):
        out, err = io.StringIO(), io.StringIO()
        argv = [str(proj), *args]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = assemble.main(argv)
        return SimpleNamespace(returncode=rc, stdout=out.getvalue(), stderr=err.getvalue())

    def run_cli(self, proj, *args, env=None):
        cmd = [sys.executable, str(SCRIPT), str(proj), *args]
        return subprocess.run(cmd, capture_output=True, text=True, env=env)


class AssembleUnitTest(_AssembleTestBase):
    """进程内高速单元测试：解析、校验、渲染、context、metrics 与回归保护。"""

    def test_exported_constants_and_estimate_tokens(self):
        self.assertEqual(assemble.DEFAULT_WARN_CHARS, 0)
        self.assertEqual(assemble.estimate_tokens(""), 0)
        self.assertGreater(assemble.estimate_tokens("中文测试句子。"), 4)
        self.assertGreater(assemble.estimate_tokens("<!-- webnovel-blueprint " + "a" * 64 + " -->"), 20)

    def test_lifecycle_idempotency_and_mtime(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        rs = self.run_inproc(proj, "status")
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertIn("V001 计划3 细纲3 写法3 同步0 待同步", rs.stdout)

        rb = self.run_inproc(proj, "build", "--volume", "1")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertIn("写入 3", rb.stdout)
        p1 = proj / "V001/写作包/第0001章.md"
        self.assertNotIn(b"\r\n", p1.read_bytes())
        mtime = p1.stat().st_mtime_ns

        rb2 = self.run_inproc(proj, "build", "--volume", "1")
        self.assertEqual(rb2.returncode, 0, rb2.stderr)
        self.assertIn("写入 0", rb2.stdout)
        self.assertEqual(mtime, p1.stat().st_mtime_ns)

        self.assertEqual(self.run_inproc(proj, "check", "--volume", "1").returncode, 0)
        self.assertEqual(self.run_inproc(proj, "check").returncode, 1)

    def test_inproc_tiktoken_stub_for_context_and_metrics(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        fake_mod = SimpleNamespace(
            get_encoding=lambda name: SimpleNamespace(name=name, encode_ordinary=lambda s: list(s))
        )
        with mock.patch.dict(sys.modules, {"tiktoken": fake_mod}):
            rc = self.run_inproc(proj, "context", "--chapters", "1", "2", "--encoding", "stub_inproc")
            self.assertEqual(rc.returncode, 0, rc.stderr)
            self.assertIn("stub_inproc 摘录", rc.stderr)
            rm = self.run_inproc(proj, "metrics", "--volume", "1", "--encoding", "stub_inproc")
            self.assertEqual(rm.returncode, 0, rm.stderr)
            self.assertIn("stub_inproc 精确计数", rm.stdout)

    def test_book_validation_codeblock_and_tilde_handling(self):
        # 卷标题下禁放 @
        proj_bad = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-2 卷一\n说明\n## 第2卷 3-4 卷二\n@* [基调] 仅卷二阴冷\n",
        }, "bad_vol_at")
        r = self.run_inproc(proj_bad, "status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("卷标题下不可放 @ 资料", r.stderr)

        # 闭合代码块跳过，~~~装饰线~~~ 不误作围栏
        proj_ok = self.make_project({
            "全书.md": (
                "# 书名\n```markdown\n## 示例非卷标题\n@1 [示例] 忽略\n```\n"
                "## 第1卷 1-1 卷一\n```\n@* [示例2] 忽略\n```\n~~~分割线~~~\n"
                "## 第2卷 2-2 卷二\n"
            ),
            "V001/细纲.md": "~~~卷前分隔~~~\n## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
        }, "code_tilde_ok")
        r_ok = self.run_inproc(proj_ok, "status")
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertIn("V001 计划1 细纲1", r_ok.stdout)
        self.assertIn("V002 计划1", r_ok.stdout)

        # 未闭合代码块（全书 / 细纲）且细纲未闭合不重复报错
        proj_ub = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n```\n未闭合代码\n## 第2卷 2-2 卷二\n",
        }, "unclosed_book")
        rub = self.run_inproc(proj_ub, "status")
        self.assertEqual(rub.returncode, 2)
        self.assertIn("代码块未闭合", rub.stderr)

        proj_up = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "~~~\n未闭合代码\n## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
        }, "unclosed_plan")
        rup = self.run_inproc(proj_up, "status")
        self.assertEqual(rup.returncode, 2)
        self.assertEqual(rup.stderr.count("代码块未闭合"), 1)
        self.assertNotIn("共发现", rup.stderr)

        # 空书 / 无卷表 / 卷号断层 / 章段断层
        for tag, txt, msg in [
            ("empty_book", "", "首行应为 # 书名"),
            ("no_vols", "# 书名\n无卷\n", "缺少卷表"),
            ("vol_gap", "# 书名\n## 第1卷 1-2 卷一\n## 第3卷 3-4 卷三\n", "不连续"),
            ("ch_gap", "# 书名\n## 第1卷 1-2 卷一\n## 第2卷 4-5 卷二\n", "不连续"),
        ]:
            p = self.make_project({"全书.md": txt}, tag)
            res = self.run_inproc(p, "status")
            self.assertEqual(res.returncode, 2, tag)
            self.assertIn(msg, res.stderr, tag)

        # 卷段倒置时不误报合法全书 @30 越界
        proj_inv = self.make_project({
            "全书.md": "# 书名\n@30 [合法设定] 有效\n## 第1卷 1-50 卷一\n## 第2卷 10-20 卷二\n",
        }, "inv_vol")
        ri = self.run_inproc(proj_inv, "status")
        self.assertEqual(ri.returncode, 2)
        self.assertIn("不连续", ri.stderr)
        self.assertNotIn("章段越界", ri.stderr)

    def test_missing_first_chapter_heading_detected(self):
        for tag, rel, body in [
            ("plan_plain", "V001/细纲.md", "起因：a\n行动：b\n结果：c\n追读：d\n"),
            ("plan_bullet_bold", "V001/细纲.md", "- **起因**：a\n"),
            ("plan_ascii_colon", "V001/细纲.md", "起因: a\n"),
            ("scene_plain", "V001/写法.md", "入场：a\n场面：b\n情绪：c\n信息：d\n"),
        ]:
            files = {"全书.md": "# 书名\n## 第1卷 1-2 卷一\n"}
            if rel.endswith("写法.md"):
                files["V001/细纲.md"] = (
                    "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n"
                    "## 第2章 二\n起因：a\n行动：b\n结果：c\n追读：d\n"
                )
            files[rel] = body
            proj = self.make_project(files, tag)
            r = self.run_inproc(proj, "status")
            self.assertEqual(r.returncode, 2, tag)
            self.assertIn("缺少章标题", r.stderr, tag)

    def test_scene_optional_title_and_mismatch_detection(self):
        proj = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 正确章名\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章 串章名\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        })
        r = self.run_inproc(proj, "status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("串章", r.stderr)

    def test_field_tolerance_colon_and_unicode_ls(self):
        proj = self.make_project({
            "全书.md": "# 《潮痕》\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 序\n- **起因**：她说：“好：来:吧”\u2028不断行\n**行动：**b\n- 结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章 序\n- 入场：a\n**场面**：b\n- **情绪**：c\n信息：d\n",
        })
        r = self.run_inproc(proj, "build")
        self.assertEqual(r.returncode, 0, r.stderr)
        pkg = (proj / "V001/写作包/第0001章.md").read_text(encoding="utf-8")
        self.assertIn("# 《潮痕》第1卷 卷一 · 第1章 序", pkg)
        self.assertNotIn("《《", pkg)
        self.assertIn("不断行", pkg)

        # 半角冒号（含加粗内）精准提示，且单处错单行不连锁报缺字段
        for tag, line in [("plain_colon", "起因: 半角"), ("bold_colon", "- **起因:**半角")]:
            proj_c = self.make_project({
                "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
                "V001/细纲.md": f"## 第1章 序\n{line}\n行动：b\n结果：c\n追读：d\n",
            }, tag)
            rc = self.run_inproc(proj_c, "status")
            self.assertEqual(rc.returncode, 2, tag)
            self.assertTrue(rc.stderr.startswith("无法组装："), rc.stderr)
            self.assertIn("请使用中文冒号", rc.stderr)
            self.assertNotIn("共发现", rc.stderr)
            self.assertNotIn("缺 起因", rc.stderr)

    def test_precise_error_messages(self):
        # 1) 超出卷末
        proj_over = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": (
                "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n"
                "## 第2章 二\n起因：a\n行动：b\n结果：c\n追读：d\n"
            ),
        }, "over")
        r = self.run_inproc(proj_over, "status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("超出卷末第1章", r.stderr)

        # 2) 起止倒置
        proj_rev = self.make_project({"全书.md": "# 书名\n@2-1 [a] x\n## 第1卷 1-2 卷一\n"}, "rev")
        r = self.run_inproc(proj_rev, "status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("起止倒置", r.stderr)

        # 3) 章内 @
        proj_at = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n@1 [x] y\n",
        }, "at_after")
        r = self.run_inproc(proj_at, "status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("资料请放到细纲首章前", r.stderr)

        # 4) 坏首章标题后紧跟 @ 不被 add_notes 二次报错
        proj_badch = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第一章 坏首章\n@bad_at_after_bad_ch\n",
        }, "bad_ch_at")
        rbc = self.run_inproc(proj_badch, "status")
        self.assertEqual(rbc.returncode, 2)
        self.assertEqual(rbc.stderr.count("细纲.md:2"), 1)

        # 5) 全角数字拒绝（re.ASCII）
        proj_fw = self.make_project({"全书.md": "# 书名\n## 第１卷 １-２ 卷一\n"}, "fw")
        self.assertEqual(self.run_inproc(proj_fw, "status").returncode, 2)

        # 6) GBK 编码错含路径
        proj_gbk = self.make_project({"全书.md": "# 书名\n## 第1卷 1-1 卷一\n".encode("gbk")}, "gbk")
        rg = self.run_inproc(proj_gbk, "status")
        self.assertEqual(rg.returncode, 2)
        self.assertIn("全书.md", rg.stderr)
        self.assertIn("编码错误", rg.stderr)

    def test_batch_error_reporting_and_cascade_prevention(self):
        proj = self.make_project({
            "全书.md": (
                "# 书名\n"
                "@9-10 [越界] x\n"
                "## 第1卷 1-4 卷一\n"
                "@* [卷下错] 禁放\n"
                "## 第2卷 5-6 卷二\n"
            ),
            "V001/细纲.md": (
                "## 第1章 一\n起因: 半角1\n行动：b\n结果：c\n"
                "## 第3章 跳过第2章\n起因：a\n行动：b\n结果：c\n追读：d\n"
                "## 第4章 四\n起因: 半角2\n行动：b\n结果：c\n追读：d\n"
            ),
            "V001/写法.md": "## 第1章 串章名\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        }, "batch_err")
        r = self.run_inproc(proj, "status")
        self.assertEqual(r.returncode, 2)
        self.assertIn("无法组装，共发现", r.stderr)
        self.assertIn("章段越界", r.stderr)
        self.assertIn("卷标题下不可放", r.stderr)
        self.assertIn("请使用中文冒号", r.stderr)
        self.assertIn("第1章缺 追读", r.stderr)
        self.assertNotIn("缺 起因", r.stderr)
        self.assertIn("应为第2章", r.stderr)
        self.assertNotIn("应为第3章", r.stderr)
        self.assertIn("串章", r.stderr)

        # 超过 20 处错误时截断展示前 20 处
        many_plans = "\n".join(f"## 第{i}章 题{i}\n起因: 半角{i}\n行动：b\n结果：c\n追读：d\n" for i in range(1, 25))
        proj_many = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-24 卷一\n",
            "V001/细纲.md": many_plans,
        }, "many_err")
        rm = self.run_inproc(proj_many, "status")
        self.assertEqual(rm.returncode, 2)
        self.assertIn("展示前 20 处", rm.stderr)
        self.assertIn("20. ", rm.stderr)
        self.assertNotIn("21. ", rm.stderr)

    def test_two_tier_note_override_and_same_file_collision(self):
        proj = self.make_project({
            "全书.md": "# 书名\n@* [文风] 轻快\n@1-2 [道具] 铜锁\n## 第1卷 1-2 卷一\n",
            "V001/细纲.md": (
                "@1 [文风] 沉重\n"
                "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n"
                "## 第2章 二\n起因：a\n行动：b\n结果：c\n追读：d\n"
            ),
            "V001/写法.md": (
                "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n"
                "## 第2章\n入场：a\n场面：b\n情绪：c\n信息：d\n"
            ),
        })
        r = self.run_inproc(proj, "build")
        self.assertEqual(r.returncode, 0, r.stderr)
        p1 = (proj / "V001/写作包/第0001章.md").read_text(encoding="utf-8")
        p2 = (proj / "V001/写作包/第0002章.md").read_text(encoding="utf-8")
        self.assertIn("- 文风：沉重", p1)
        self.assertIn("- 道具：铜锁", p1)
        self.assertIn("- 文风：轻快", p2)

        proj_dup = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-2 卷一\n",
            "V001/细纲.md": "@* [文风] A\n@1 [文风] B\n## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
        }, "dup")
        r2 = self.run_inproc(proj_dup, "status")
        self.assertEqual(r2.returncode, 2)
        self.assertIn("重叠", r2.stderr)

    def test_context_continuity_span_folding_and_preamble_isolation(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
            "V002/细纲.md": BASE_V2_PLAN,
        })
        # 卷中带入上章结果/追读 + 上章落笔
        r_mid = self.run_inproc(proj, "context", "--chapters", "2", "3")
        self.assertEqual(r_mid.returncode, 0, r_mid.stderr)
        self.assertIn("上章结果：有人代缴税，阿宁拿到正联。 追读：谁替她家交税？", r_mid.stdout)
        self.assertIn("上章落笔：入场：阿宁视角，傍晚税棚。 情绪：先盼后冷。 信息：只见日期船号和印。", r_mid.stdout)

        # 卷首第1卷
        r_v1 = self.run_inproc(proj, "context", "--chapters", "1", "3")
        self.assertEqual(r_v1.returncode, 0, r_v1.stderr)
        self.assertIn("入卷条件：入卷时阿宁必须在当天替父亲销掉空船泊位，否则领不回押金。", r_v1.stdout)
        self.assertIn("@1-2 [税票] 正联背面有三道针眼。", r_v1.stdout)

        # 卷首第2卷：带入上卷末章结果/追读与落笔
        r_v2 = self.run_inproc(proj, "context", "--chapters", "4", "4")
        self.assertEqual(r_v2.returncode, 0, r_v2.stderr)
        self.assertIn("入卷条件：因停业只能借工抵债，借此接近封存船册。", r_v2.stdout)
        self.assertIn("上卷末章结果：发现代缴人是船行东家，自家活计被断。 追读：断了活计后怎么查船册？", r_v2.stdout)
        self.assertIn("上卷末章落笔：情绪：震惊而无退路。 信息：名录只露姓氏。", r_v2.stdout)

        # 卷中无写法降级 + @本批
        proj_noscene = self.make_project({
            "全书.md": "# 书名\n@1, 2, 3 [标签] 有效\n## 第1卷 1-3 卷一\n",
            "V001/细纲.md": BASE_V1_PLAN,
        }, "noscene")
        rn = self.run_inproc(proj_noscene, "context", "--chapters", "2", "3")
        self.assertEqual(rn.returncode, 0, rn.stderr)
        self.assertIn("上章结果：", rn.stdout)
        self.assertNotIn("上章落笔：", rn.stdout)
        self.assertIn("@本批 [标签] 有效", rn.stdout)

        # 区间折叠 1,2,3,5 -> 1-3,5 与中间卷无上卷不崩
        proj_fold = self.make_project({
            "全书.md": "# 书名\n@1, 2, 3, 5 [线索] 折\n## 第1卷 1-6 卷一\n",
            "V001/细纲.md": "\n".join(
                f"## 第{i}章 题{i}\n起因：a\n行动：b\n结果：c\n追读：d\n" for i in range(1, 7)
            ),
        }, "fold")
        r_fold = self.run_inproc(proj_fold, "context", "--chapters", "1", "6")
        self.assertEqual(r_fold.returncode, 0, r_fold.stderr)
        self.assertIn("@1-3,5 [线索] 折", r_fold.stdout)

        proj_midv = self.make_project({
            "全书.md": "# 书名\n## 第3卷 61-62 中卷\n",
            "V003/细纲.md": "## 第61章 题\n起因：a\n行动：b\n结果：c\n追读：d\n",
        }, "midv")
        r_midv = self.run_inproc(proj_midv, "context", "--chapters", "61", "61")
        self.assertEqual(r_midv.returncode, 0, r_midv.stderr)
        self.assertIn("卷首，请核对入卷条件。", r_midv.stdout)

        # ### 入卷 分节防剧透 + 首章前单条列表字段宽容 vs 连续>=2/孤立字段拦截
        proj_sec = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-2 卷一\n",
            "V001/细纲.md": (
                "# 第1卷 卷一\n"
                "### 卷纲概要\n本卷主线概况。\n"
                "### 入卷条件与本卷问题\n主角身无分文，三天内必须筹到赎金。\n"
                "### 按事件分段\n- 第1-2章：潜入当铺。\n- **结果**：真相大白，真凶是亲舅舅（超级剧透）！\n"
                "### 变化与交接\n卷末老宅被封，下卷逃往北境。\n\n"
                "## 第1章 借钱\n起因：a\n行动：b\n结果：c\n追读：d\n"
            ),
        }, "sections")
        rs = self.run_inproc(proj_sec, "context", "--chapters", "1", "1")
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertIn("入卷条件：主角身无分文，三天内必须筹到赎金。", rs.stdout)
        self.assertNotIn("亲舅舅", rs.stdout)
        self.assertNotIn("逃往北境", rs.stdout)
        self.assertNotIn("本卷主线概况", rs.stdout)

        # 无“入卷”标题取首个 ### 子节
        proj_first = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": (
                "### 开篇局面\n开局欠债十万。\n"
                "### 后续反转\n幕后黑手剧透。\n"
                "## 第1章 借钱\n起因：a\n行动：b\n结果：c\n追读：d\n"
            ),
        }, "first_sec")
        rf = self.run_inproc(proj_first, "context", "--chapters", "1", "1")
        self.assertEqual(rf.returncode, 0, rf.stderr)
        self.assertIn("入卷条件：开局欠债十万。", rf.stdout)
        self.assertNotIn("幕后黑手剧透", rf.stdout)

        proj_run = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-2 卷一\n",
            "V001/细纲.md": (
                "### 按事件分段\n- **起因**：漏了标题\n- **行动**：连续第二条\n"
                "## 第2章 二\n起因：a\n行动：b\n结果：c\n追读：d\n"
            ),
        }, "pre_run")
        self.assertEqual(self.run_inproc(proj_run, "status").returncode, 2)

        proj_orphan = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "### 按事件分段\n- **结果**：忘了写章标题\n",
        }, "pre_orphan")
        self.assertEqual(self.run_inproc(proj_orphan, "status").returncode, 2)

        # 无分节超长 preamble 仅在 stderr 提示且不截断
        long_pre = "这是一段没有使用三级标题分节的超长卷首背景说明文字。" * 25
        proj_long = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": f"# 第1卷 卷一\n{long_pre}\n## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
        }, "long_pre")
        rl = self.run_inproc(proj_long, "context", "--chapters", "1", "1")
        self.assertEqual(rl.returncode, 0)
        self.assertIn("建议用 ### 入卷条件 分节防膨胀", rl.stderr)
        self.assertIn(long_pre, rl.stdout)

    def test_allow_partial_workflow(self):
        proj = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-5 卷一\n",
            "V001/细纲.md": (
                "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n"
                "## 第2章 二\n起因：a\n行动：b\n结果：c\n追读：d\n"
            ),
            "V001/写法.md": "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        })
        self.assertEqual(self.run_inproc(proj, "build").returncode, 2)
        self.assertEqual(self.run_inproc(proj, "context", "--chapters", "1", "1", "--allow-partial").returncode, 2)

        rb = self.run_inproc(proj, "build", "--allow-partial")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertIn("写入 1", rb.stdout)
        self.assertEqual(self.run_inproc(proj, "check", "--allow-partial").returncode, 0)
        self.assertEqual(self.run_inproc(proj, "check").returncode, 2)

        # 防空库假绿
        proj_empty = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-3 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
        }, "empty_partial")
        self.assertEqual(self.run_inproc(proj_empty, "check", "--allow-partial").returncode, 1)

        # 写法超过细纲报错
        proj_exceed = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-3 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": (
                "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n"
                "## 第2章\n入场：a\n场面：b\n情绪：c\n信息：d\n"
            ),
        }, "exceed_partial")
        self.assertEqual(self.run_inproc(proj_exceed, "status", "--allow-partial").returncode, 2)

    def test_false_positive_elimination_and_conflict_protection(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        self.assertEqual(self.run_inproc(proj, "build", "--volume", "1").returncode, 0)
        p1 = proj / "V001/写作包/第0001章.md"
        p2 = proj / "V001/写作包/第0002章.md"
        p3 = proj / "V001/写作包/第0003章.md"

        # BOM / CRLF / 末尾无换行 / 末尾多空行均无假阳性
        p1.write_bytes(b"\xef\xbb\xbf" + p1.read_bytes())
        p2.write_bytes(p2.read_bytes().replace(b"\n", b"\r\n"))
        p3.write_bytes(p3.read_bytes().rstrip(b"\n"))
        self.assertEqual(self.run_inproc(proj, "check", "--volume", "1").returncode, 0)
        p3.write_bytes(p3.read_bytes() + b"\n\n\n")
        self.assertEqual(self.run_inproc(proj, "check", "--volume", "1").returncode, 0)

        # 更新源稿后无冲突覆写回纯净 LF
        (proj / "V001/写法.md").write_text(BASE_V1_SCENE.replace("先盼后冷", "先盼后冷改"), encoding="utf-8")
        r = self.run_inproc(proj, "build", "--volume", "1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(b"\r\n", p1.read_bytes())
        self.assertFalse(p1.read_bytes().startswith(b"\xef\xbb\xbf"))

        # 真实人工修改保护 + 原子中止（写入 0）
        p1.write_text(p1.read_text(encoding="utf-8") + "作者手补\n", encoding="utf-8")
        (proj / "V001/写法.md").write_text(BASE_V1_SCENE.replace("憋闷转警惕", "憋闷转警惕改"), encoding="utf-8")
        rs = self.run_inproc(proj, "status", "--volume", "1")
        self.assertEqual(rs.returncode, 0)
        self.assertIn("冲突 1", rs.stdout)
        self.assertIn("人工修改或同名文件，已保护 1 个", rs.stderr)

        rb = self.run_inproc(proj, "build", "--volume", "1")
        self.assertEqual(rb.returncode, 1)
        self.assertIn("存在 1 个冲突文件，本次 build 已中止（写入 0）", rb.stdout)
        self.assertNotIn("憋闷转警惕改", p2.read_text(encoding="utf-8"))

        # 同名目录作冲突不崩溃
        p3.unlink()
        p3.mkdir()
        rs2 = self.run_inproc(proj, "status", "--volume", "1")
        self.assertEqual(rs2.returncode, 0)
        self.assertIn("冲突 2", rs2.stdout)

    def test_extra_only_preserves_file_and_updates_planned_packages(self):
        proj = self.make_project({
            "全书.md": "# 潮痕\n## 第1卷 1-3 无船的税\n",
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
            "V001/写作包/作者备注.md": "保留",
        })
        result = self.run_inproc(proj, "build")
        self.assertEqual(result.returncode, 1)
        self.assertIn("写入 3", result.stdout)
        self.assertEqual((proj / "V001/写作包/作者备注.md").read_text(encoding="utf-8"), "保留")
        self.assertIn("同步3", self.run_inproc(proj, "status").stdout)

    def test_genre_override_and_temporary_voice_scope(self):
        proj = self.make_project({
            "全书.md": "# 潮痕\n@* [文风] 交锋戏对白约30%\n## 第1卷 1-3 无船的税\n",
            "V001/细纲.md": "@2 [声纹-伙计] 称客人为掌柜\n@3 [文风] 独行无对白\n" + BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        self.assertEqual(self.run_inproc(proj, "build").returncode, 0)
        packs = sorted((proj / "V001/写作包").glob("*.md"))
        first, second, third = [p.read_text(encoding="utf-8") for p in packs]
        self.assertIn("称客人为掌柜", second)
        self.assertNotIn("声纹-伙计", first + third)
        self.assertIn("30%", second)
        self.assertIn("独行无对白", third)
        self.assertNotIn("30%", third)

    def test_extra_filtering_and_truncation(self):
        proj = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n",
            "V001/写作包/.DS_Store": b"\x00\x01",
            "V001_bak/写作包/第0001章.md": "备份",
            "V002_old/写作包/第0002章.md": "旧卷备份",
        })
        self.assertEqual(self.run_inproc(proj, "build").returncode, 0)
        self.assertEqual(self.run_inproc(proj, "check").returncode, 0)

        # 多余子目录与损坏软链被 extra 捕获（Windows 非提权环境跳过 symlink 断言）
        (proj / "V001/写作包/旧包.md").mkdir(parents=True)
        sym_path = proj / "V001/写作包/第9999章.md"
        sym_created = False
        try:
            os.symlink(proj / "不存在的目标.md", sym_path)
            sym_created = True
        except OSError:
            pass
        r_sym = self.run_inproc(proj, "check")
        self.assertEqual(r_sym.returncode, 1)
        self.assertIn(f"计划外文件 {2 if sym_created else 1} 个", r_sym.stderr)
        (proj / "V001/写作包/旧包.md").rmdir()
        if sym_created:
            sym_path.unlink()

        # 未规划卷 V002/写作包/*.md + 前 10 项截断
        for i in range(2, 14):
            (proj / f"V001/写作包/第{i:04d}章.md").write_text("残留", encoding="utf-8")
        (proj / "V002/写作包").mkdir(parents=True)
        (proj / "V002/写作包/第0099章.md").write_text("未规划卷", encoding="utf-8")

        rs = self.run_inproc(proj, "status")
        self.assertEqual(rs.returncode, 0)
        self.assertIn("有多余文件", rs.stdout)
        self.assertIn("计划外文件 13 个（仅列前10项）", rs.stderr)
        self.assertEqual(self.run_inproc(proj, "build").returncode, 1)
        self.assertEqual(self.run_inproc(proj, "check").returncode, 1)

    def test_cli_arg_validation_and_order(self):
        proj = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：" + "甲" * 1200 + "\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        })
        # 默认 --warn-chars=0 不报警；显式 >0 启用
        r = self.run_inproc(proj, "status")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("超过", r.stdout)
        rw = self.run_inproc(proj, "status", "--warn-chars", "500")
        self.assertEqual(rw.returncode, 0)
        self.assertIn("超过 500 字符", rw.stdout)

        # 非法参数值与跨子命令参数均返 2
        for bad_args in (
            ("status", "--warn-chars", "-1"),
            ("build", "--next", "0"),
            ("status", "--next", "2"),
            ("status", "--with-skill"),
            ("context", "--chapters", "1", "1", "--warn-chars", "500"),
            ("context", "--chapters", "1", "1", "--next", "2"),
            ("metrics", "--batch-size", "4"),
        ):
            self.assertEqual(self.run_inproc(proj, *bad_args).returncode, 2, bad_args)

        # 参数错优先于路径 IO 与 tiktoken 加载
        r_order1 = self.run_inproc(self.root / "NO_SUCH", "status", "--warn-chars", "-1", "--encoding", "bad_enc")
        self.assertEqual(r_order1.returncode, 2)
        self.assertIn("--warn-chars 不可为负", r_order1.stderr)
        r_order2 = self.run_inproc(self.root / "NO_SUCH", "build", "--next", "0", "--encoding", "bad_enc")
        self.assertEqual(r_order2.returncode, 2)
        self.assertIn("--next 必须为正整数", r_order2.stderr)
        r_order3 = self.run_inproc(self.root / "NO_SUCH", "context", "--chapters", "3", "1", "--encoding", "bad_enc")
        self.assertEqual(r_order3.returncode, 2)
        self.assertIn("请选择同卷内有效的起止章号", r_order3.stderr)

        # 写作包为普通文件时 status 报 rc=2
        proj_file = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写作包": "not a dir",
        }, "dest_file")
        rf = self.run_inproc(proj_file, "status")
        self.assertEqual(rf.returncode, 2)
        self.assertIn("不是目录", rf.stderr)

    def test_metrics_objective_diagnostics(self):
        # 1) 非基座巨肥标签触发 Top 3 告警，不含已删除的滚雪球/4-gram/状态审计
        proj_fat = self.make_project({
            "全书.md": (
                "# 书名\n"
                "@* [巨肥设定] " + "这是一段把整本世界观塞进全书标签导致的严重臃肿设定描述。" * 25 + "\n"
                "## 第1卷 1-1 卷一\n"
            ),
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        }, "metrics_fat")
        r = self.run_inproc(proj_fat, "metrics", "--with-skill", "--warn-chars", "200")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("离线估算", r.stdout)
        self.assertIn("静态 Skill Prompt 体检", r.stdout)
        self.assertIn("源稿体积（不含质检、进度及模型调用）", r.stdout)
        self.assertIn("复用放大倍数", r.stdout)
        self.assertIn("超长提醒：1 包超过 200 字符", r.stdout)
        self.assertIn("@ 设定倾倒过肥告警", r.stdout)
        self.assertIn("[巨肥设定]", r.stdout)
        for removed in ("会话滚雪球估算", "复述细纲告警", "跨章落笔雷同告警", "状态一致性"):
            self.assertNotIn(removed, r.stdout)

        # 短章中的标签不能影响超标章节的归因。
        mixed = self.make_project({
            "全书.md": "# 书名\n@1 [长设定] " + "长" * 600 + "\n@2 [无关] 短\n## 第1卷 1-2 卷一\n",
            "V001/细纲.md": "".join(f"## 第{i}章 一\n起因：a\n行动：b\n结果：c\n追读：d\n" for i in (1, 2)),
            "V001/写法.md": "".join(f"## 第{i}章\n入场：a\n场面：b\n情绪：c\n信息：d\n" for i in (1, 2)),
        }, "mixed")
        result = self.run_inproc(mixed, "metrics")
        self.assertIn("[长设定]", result.stdout)
        self.assertNotIn("[无关]", result.stdout)

        # 2) 文风/声纹基座再长也不误报设定倾倒过肥
        proj_base = self.make_project({
            "全书.md": (
                "# 潮痕\n"
                "@* [文风] " + "篇幅约2000字｜近距离第三人称｜短句强对话｜潮湿港口感官｜禁旁白说教。" * 10 + "\n"
                "@* [声纹-陈砚] " + "阶段1·受压隐忍｜短句低声｜自称我｜习惯数硬币｜禁当众发飙。" * 8 + "\n"
                "## 第1卷 1-1 卷一\n"
            ),
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        }, "metrics_base")
        rb = self.run_inproc(proj_base, "metrics")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertIn("文风/声纹基座", rb.stdout)
        self.assertNotIn("@ 设定倾倒过肥告警", rb.stdout)

    # 回归 1：顺序跨卷构建幂等测试（先写 V001 并 build/check --volume 1，后加 V002 并 build --volume 2，再全书 check 返回 0）
    def test_sequential_cross_volume_build_idempotency(self):
        proj = self.make_project({
            "全书.md": (
                "# 潮痕\n"
                "@* [文风] 近距离第三人称。\n"
                "@1-3 [声纹-主角] 阶段1·底层｜自称我\n"
                "@4-6 [声纹-主角] 阶段2·立威｜自称陈某\n"
                "@1-3 [伤势-主角] 左腕青紫\n"
                "## 第1卷 1-3 卷一\n"
                "## 第2卷 4-6 卷二\n"
            ),
            "V001/细纲.md": "\n".join(f"## 第{i}章 题{i}\n起因：a\n行动：b\n结果：c\n追读：d\n" for i in range(1, 4)),
            "V001/写法.md": "\n".join(f"## 第{i}章\n入场：a\n场面：b\n情绪：c\n信息：d\n" for i in range(1, 4)),
        }, "seq_xvol")

        # 阶段 1：此时 V002 尚不存在，先构建并验收 V001
        self.assertEqual(self.run_inproc(proj, "build", "--volume", "1").returncode, 0)
        self.assertEqual(self.run_inproc(proj, "check", "--volume", "1").returncode, 0)
        p3 = proj / "V001/写作包/第0003章.md"
        p3_bytes_before = p3.read_bytes()

        # 阶段 2：后续新增 V002（含本卷覆盖的 @ 状态）并仅构建 V002
        (proj / "V002").mkdir()
        (proj / "V002/细纲.md").write_text(
            "@4 [伤势-主角] 伤愈\n"
            + "\n".join(f"## 第{i}章 题{i}\n起因：a\n行动：b\n结果：c\n追读：d\n" for i in range(4, 7)),
            encoding="utf-8",
        )
        (proj / "V002/写法.md").write_text(
            "\n".join(f"## 第{i}章\n入场：a\n场面：b\n情绪：c\n信息：d\n" for i in range(4, 7)),
            encoding="utf-8",
        )
        self.assertEqual(self.run_inproc(proj, "build", "--volume", "2").returncode, 0)

        # 全书 check 必须直接返回 0，且 V001 第 3 章哈希/字节零漂移
        rc_all = self.run_inproc(proj, "check")
        self.assertEqual(rc_all.returncode, 0, rc_all.stdout + rc_all.stderr)
        self.assertEqual(p3.read_bytes(), p3_bytes_before)

        # 反向：单卷 check 也保持 0
        self.assertEqual(self.run_inproc(proj, "check", "--volume", "1").returncode, 0)
        self.assertEqual(self.run_inproc(proj, "check", "--volume", "2").returncode, 0)

    def test_cross_volume_role_change_and_expired_authority(self):
        # 接任发生在卷口，旧声纹、权限不得外溢，下一章的正式任命不得提前。
        proj = self.make_project({
            "全书.md": (
                "# 灯下\n"
                "@1 [权限-乔英] 代管库钥\n"
                "@2-3 [权限-乔英] 库钥已交还，私人铺面仍在\n"
                "@1 [声纹-乔英] 阶段1·管事｜短句｜本行｜报号｜不谈家事\n"
                "@2-3 [声纹-乔英] 阶段2·卸任｜慢问｜我｜先听｜不再发令\n"
                "@3 [任命] 新管事获任命\n"
                "## 第1卷 1-1 交钥\n## 第2卷 2-3 留灯\n"
            ),
            "V001/细纲.md": "## 第1章 交钥\n起因：任满\n行动：交接\n结果：封箱\n追读：谁来守夜\n",
            "V001/写法.md": "## 第1章\n入场：库门前\n场面：交钥\n情绪：释然\n信息：继任未定\n",
            "V002/细纲.md": (
                "@2 [自检-交接] 分清守夜和开库\n"
                "## 第2章 守夜\n起因：无人接班\n行动：自愿留灯\n结果：守到天亮\n追读：谁接班\n"
                "## 第3章 来人\n起因：任命送达\n行动：验印\n结果：开库\n追读：缺了什么\n"
            ),
            "V002/写法.md": (
                "## 第2章\n入场：门外\n场面：点灯\n情绪：迟疑\n信息：未见公文\n"
                "## 第3章\n入场：清晨\n场面：拆信\n情绪：放松\n信息：新管事到场\n"
            ),
        })
        for args in (("build", "--volume", "1"), ("build", "--volume", "2"), ("check",)):
            res = self.run_inproc(proj, *args)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        packs = [(proj / f"V{vol:03}/写作包/第{ch:04}章.md").read_text(encoding="utf-8")
                 for ch, vol in enumerate((1, 2, 2), 1)]
        for ch, pack in enumerate(packs, 1):
            for fact, chapters in (
                ("代管库钥", {1}), ("阶段1·管事", {1}), ("私人铺面仍在", {2, 3}),
                ("阶段2·卸任", {2, 3}), ("分清守夜和开库", {2}), ("新管事获任命", {3}),
            ):
                self.assertEqual(fact in pack, ch in chapters, (fact, ch))

    # 回归 2：可选 ## 成文自检（无 [自检] 时不渲染且与 v0 包字节兼容；有 [自检]/[自检-*] 时剥离并归位）
    def test_optional_self_check_and_v0_byte_compatibility(self):
        proj = self.make_project({
            "全书.md": (
                "# 雨停之前\n"
                "@1-2 [视角] 第三人称限知。\n"
                "@2 [自检] 必须点出三道针眼细节。\n"
                "@2 [自检-节奏] 结尾落在雨声停顿处。\n"
                "@3 [自检] 仅有自检标签无其他适用设定。\n"
                "## 第1卷 1-3 今晚的邮戳\n"
            ),
            "V001/细纲.md": (
                "## 第1章 借我用一天\n起因：a1\n行动：b1\n结果：c1\n追读：d1\n"
                "## 第2章 少掉的一天\n起因：a2\n行动：b2\n结果：c2\n追读：d2\n"
                "## 第3章 空适用章\n起因：a3\n行动：b3\n结果：c3\n追读：d3\n"
            ),
            "V001/写法.md": (
                "## 第1章\n入场：e1\n场面：f1\n情绪：g1\n信息：h1\n"
                "## 第2章\n入场：e2\n场面：f2\n情绪：g2\n信息：h2\n"
                "## 第3章\n入场：e3\n场面：f3\n情绪：g3\n信息：h3\n"
            ),
        }, "opt_self_check")
        r = self.run_inproc(proj, "build")
        self.assertEqual(r.returncode, 0, r.stderr)

        # 第 1 章无 [自检]：精确等于 v0 格式字节，无 ## 成文自检
        p1 = (proj / "V001/写作包/第0001章.md").read_text(encoding="utf-8")
        expected_v0_body = (
            "# 《雨停之前》第1卷 今晚的邮戳 · 第1章 借我用一天\n\n"
            "## 本章适用\n"
            "- 视角：第三人称限知。\n\n"
            "## 剧情\n"
            "- 起因：a1\n- 行动：b1\n- 结果：c1\n- 追读：d1\n\n"
            "## 落笔\n"
            "- 入场：e1\n- 场面：f1\n- 情绪：g1\n- 信息：h1\n"
        )
        self.assertEqual(p1, assemble.marker(expected_v0_body) + expected_v0_body)
        self.assertNotIn("## 成文自检", p1)

        # 第 2 章有 [自检] 与 [自检-节奏]：从 ## 本章适用剥离并归位为 - [ ] {val}
        p2 = (proj / "V001/写作包/第0002章.md").read_text(encoding="utf-8")
        applicable, _, rest = p2.partition("## 剧情")
        self.assertIn("- 视角：第三人称限知。", applicable)
        self.assertNotIn("自检", applicable)
        self.assertIn(
            "## 成文自检\n- [ ] 必须点出三道针眼细节。\n- [ ] 结尾落在雨声停顿处。\n",
            rest,
        )
        self.assertNotIn("专属特检：", rest)
        self.assertNotIn("去AI味与对白", rest)

        # 第 3 章仅有 [自检]：省略 ## 本章适用，保留 ## 成文自检
        p3 = (proj / "V001/写作包/第0003章.md").read_text(encoding="utf-8")
        self.assertNotIn("## 本章适用", p3)
        self.assertIn("## 成文自检\n- [ ] 仅有自检标签无其他适用设定。\n", p3)

    # 回归 3：build --next N 复用内存数据（不重复读盘）且不遗漏卷首 ### 入卷 分节与上卷末章落笔衔接
    def test_build_next_reuses_memory_with_preamble_and_prev_vol(self):
        v2_plan_sectioned = (
            "# 第2卷 在册之人\n"
            "### 卷纲概要\n整卷走向概要。\n"
            "### 入卷条件\n因停业只能借工抵债，借此接近封存船册。\n"
            "### 卷末剧透\n大反派是盐行幕后管事（绝不可泄漏）！\n\n"
            "## 第4章 借工抵债\n"
            "起因：活计被断后无米下锅。\n行动：阿宁去船行外围揽搬运杂活。\n"
            "结果：获准进库房清点旧箱。\n追读：船册是否藏在库房里？\n"
        )
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": "## 第1章\n入场：阿宁视角，傍晚税棚。\n场面：核对存根。\n情绪：先盼后冷。\n信息：见三道针眼。\n",
            "V002/细纲.md": v2_plan_sectioned,
        }, "next_mem")

        # 场景 A：卷内续写（只读 V001 细纲与写法各 1 次）
        read_paths = []
        orig_read = assemble.read_text

        def spy_read(path):
            read_paths.append(path.relative_to(proj).as_posix() if path.is_relative_to(proj) else str(path))
            return orig_read(path)

        with mock.patch.object(assemble, "read_text", side_effect=spy_read):
            r1 = self.run_inproc(proj, "build", "--volume", "1", "--next", "2", "--allow-partial")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("写入 1", r1.stdout)
        self.assertIn("第1卷 无船的税 · 第2至3章", r1.stdout)
        self.assertIn("上章落笔：入场：阿宁视角，傍晚税棚。", r1.stdout)
        self.assertEqual(read_paths.count("V001/细纲.md"), 1)
        self.assertEqual(read_paths.count("V001/写法.md"), 1)

        # 场景 B：V001 写齐，全书 build --next 2 跨入 V002 卷首（全零二次读盘 + ### 入卷隔离 + 上卷末章落笔）
        (proj / "V001/写法.md").write_text(BASE_V1_SCENE, encoding="utf-8")
        read_paths.clear()
        with mock.patch.object(assemble, "read_text", side_effect=spy_read):
            r2 = self.run_inproc(proj, "build", "--next", "2", "--allow-partial")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertNotIn("V001 计划3", r2.stdout)
        self.assertIn("第2卷 在册之人 · 第4至4章", r2.stdout)
        self.assertIn("入卷条件：因停业只能借工抵债，借此接近封存船册。", r2.stdout)
        self.assertNotIn("大反派是盐行幕后管事", r2.stdout)
        standalone = self.run_inproc(proj, "context", "--chapters", "4", "4")
        self.assertEqual(standalone.returncode, 0)
        self.assertEqual(r2.stdout.split("--- 下一批 context ---\n", 1)[1], standalone.stdout)
        self.assertIn("上卷末章结果：发现代缴人是船行东家，自家活计被断。", r2.stdout)
        self.assertIn("上卷末章落笔：情绪：震惊而无退路。 信息：名录只露姓氏。", r2.stdout)
        self.assertEqual(read_paths.count("V001/细纲.md"), 1)
        self.assertEqual(read_paths.count("V001/写法.md"), 1)
        self.assertEqual(read_paths.count("V002/细纲.md"), 1)

        # 场景 C：单卷 build --volume 2 --next 2 也能自动衔接 V001 末章落笔
        r3 = self.run_inproc(proj, "build", "--volume", "2", "--next", "2", "--allow-partial")
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn("上卷末章落笔：情绪：震惊而无退路。", r3.stdout)
        self.assertNotIn("大反派是盐行幕后管事", r3.stdout)

        # 场景 D：V001 全部齐备时输出验收提示
        r4 = self.run_inproc(proj, "build", "--volume", "1", "--next", "2")
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertIn("目标范围写法已全部齐备", r4.stdout)

    def test_pack_on_demand_zero_disk_write_and_byte_exact(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        }, "pack_mem")
        rp = self.run_inproc(proj, "pack", "--chapters", "1", "1")
        self.assertEqual(rp.returncode, 0, rp.stderr)
        self.assertFalse((proj / "V001/写作包").exists())
        self.assertIn("按需渲染 1 包", rp.stderr)

        rb = self.run_inproc(proj, "build", "--volume", "1")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        disk_p1 = (proj / "V001/写作包/第0001章.md").read_text(encoding="utf-8")
        self.assertEqual(rp.stdout, disk_p1)

        rp_multi = self.run_inproc(proj, "pack", "--chapters", "1", "3")
        self.assertEqual(rp_multi.returncode, 0, rp_multi.stderr)
        self.assertIn("按需渲染 3 包", rp_multi.stderr)
        self.assertIn("第3章 无船之证", rp_multi.stdout)

    def test_incremental_cache_fast_path_and_invalidation(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        }, "inc_cache")
        self.assertEqual(self.run_inproc(proj, "build", "--volume", "1").returncode, 0)
        self.assertTrue((proj / assemble.CACHE_FILE).is_file())

        # 命中缓存快路径：status / check / warm build 不再读任何写作包文件
        read_paths = []
        orig_read = assemble.read_text

        def spy_read(path):
            read_paths.append(path.relative_to(proj).as_posix() if path.is_relative_to(proj) else str(path))
            return orig_read(path)

        with mock.patch.object(assemble, "read_text", side_effect=spy_read):
            self.assertEqual(self.run_inproc(proj, "status", "--volume", "1").returncode, 0)
            self.assertEqual(self.run_inproc(proj, "check", "--volume", "1").returncode, 0)
            self.assertEqual(self.run_inproc(proj, "build", "--volume", "1").returncode, 0)
        self.assertFalse(any("写作包/" in p for p in read_paths), read_paths)

        # 人工篡改包内容必须触发冲突检测（即使缓存存在）
        p1 = proj / "V001/写作包/第0001章.md"
        p1.write_text(p1.read_text(encoding="utf-8") + "人工手改\n", encoding="utf-8")
        rc = self.run_inproc(proj, "check", "--volume", "1")
        self.assertEqual(rc.returncode, 1)
        self.assertIn("冲突 1", rc.stdout)

    def test_metrics_linear_fast_path_exact_parity(self):
        proj = self.make_project({
            "全书.md": (
                "# 潮痕\n"
                "@* [文风] 近距离第三人称。\n"
                "@1-2 [税票] 正联背面有三道针眼。\n"
                "@2 [自检] 核对三道针眼细节。\n"
                "## 第1卷 1-3 无船的税\n"
            ),
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        }, "metrics_parity")
        rm = self.run_inproc(proj, "metrics")
        self.assertEqual(rm.returncode, 0, rm.stderr)
        # 逐包用 estimate_tokens(data) 精确重算，验证与线性快路径输出 100% 相等
        errors = []
        book = assemble.load_book(proj, errors)
        s, e, name = book.volumes[1]
        vol = assemble.load_volume(proj, 1, s, e, name, errors)
        expected_tok = sum(assemble.estimate_tokens(data) for _, _, data, _, _ in assemble.iter_packages(book, vol, 0))
        self.assertIn(f"/{expected_tok} tok", rm.stdout)

    def test_audit_catches_hard_ledger_defects_and_zero_false_positive(self):
        # 1) 干净基准稿（BASE_BOOK + BASE_V1_PLAN）应 0 P0 / 0 WARN，返回 0
        clean = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        }, "audit_clean")
        rc = self.run_inproc(clean, "audit", "--volume", "1")
        self.assertEqual(rc.returncode, 0, rc.stdout + rc.stderr)
        self.assertIn("P0 0 条，WARN 0 条", rc.stdout)

        # 2) 人为埋入 6 类硬账缺陷：声纹回退、卷级覆写到期回流、未出场挂声纹、状态断档、撞名、稀疏章+相邻复读
        buggy = self.make_project({
            "全书.md": (
                "# 审计压测\n"
                "@* [权限-林青] 管库钥匙\n"
                "@1-2 [声纹-林青] 阶段2·立威｜短句\n"
                "@3-4 [声纹-林青] 阶段1·底层｜退回\n"
                "@1-4 [声纹-林清] 阶段1·幕后｜未出场角色\n"
                "@1,4 [伤势-林青] 左腕扭伤\n"
                "## 第1卷 1-4 卷一\n"
            ),
            "V001/细纲.md": (
                "@1-2 [权限-林青] 已交还钥匙\n"
                "## 第1章 一\n"
                "起因：林青在税棚面对东家施压，必须在日落前核清去年的沉船旧账并交出账册原件。\n"
                "行动：林青翻检账本找到涂改页，当众核对存根印泥并逼迫掌柜签字画押以留证。\n"
                "结果：拿到涂改存根并逼停封账，但彻底得罪船行东家导致自家铺面被断货。\n"
                "追读：东家派人堵门，林青如何脱身？\n"
                "## 第2章 二\n"
                "起因：林青离开税棚后发现旧巷已被船行伙计封锁，必须在天黑前把存根送到衙门。\n"
                "行动：林青翻检账本找到涂改页，当众核对存根印泥并逼迫掌柜签字画押以留证。\n"
                "结果：拿到涂改存根并逼停封账，但彻底得罪船行东家导致自家铺面被断货。\n"
                "追读：东家派人堵门，林青如何脱身？\n"
                "## 第3章 三\n"
                "起因：林青潜入码头仓库查旧船名录，避开巡夜护院并寻找当年签字的旧账房。\n"
                "行动：林青用暗号敲门并出示存根换取旧账房信任，逐条核对当年出港日期与税银。\n"
                "结果：确认失踪渡船其实改名继续跑货，幕后真凶另有其人。\n"
                "追读：幕后真凶是谁？\n"
                "## 第4章 四\n"
                "起因：林青回家。\n"
                "行动：喝水。\n"
                "结果：睡觉。\n"
                "追读：明天再说。\n"
            ),
        }, "audit_buggy")
        rb = self.run_inproc(buggy, "audit", "--volume", "1")
        self.assertEqual(rb.returncode, 1, rb.stdout + rb.stderr)
        for code in ("VOICE_REGRESS", "OVERRIDE_REVERT", "VOICE_UNAPPEARED", "STATE_GAP", "NAME_SIMILAR", "THIN_CHAPTER", "ADJACENT_REPEAT"):
            self.assertIn(f"[{code}]", rb.stdout, f"未检出 {code}:\n{rb.stdout}")

    def test_checklist_slicing_saves_tokens(self):
        # 无需已有项目目录即可运行
        r_brain = self.run_inproc(self.root / "NON_EXISTENT", "checklist", "--stage", "brain", "--platform", "fanqie")
        self.assertEqual(r_brain.returncode, 0, r_brain.stderr)
        self.assertIn("|01 定位|", r_brain.stdout)
        self.assertIn("|04 试读|", r_brain.stdout)
        self.assertNotIn("|05 追读|", r_brain.stdout)
        self.assertIn("番茄视角", r_brain.stdout)
        self.assertNotIn("起点视角", r_brain.stdout)
        self.assertIn("节省", r_brain.stderr)

        r_coarse = self.run_inproc(self.root / "NON_EXISTENT", "checklist", "--stage", "coarse", "--platform", "qidian", "--genre", "系统,玄幻")
        self.assertEqual(r_coarse.returncode, 0, r_coarse.stderr)
        self.assertIn("|35 爽感与雷区|", r_coarse.stdout)
        self.assertNotIn("|28 视角与表达|", r_coarse.stdout)
        self.assertIn("系统、面板、模拟器流", r_coarse.stdout)
        self.assertIn("玄幻、仙侠、升级、游戏", r_coarse.stdout)
        self.assertNotIn("悬疑、推理", r_coarse.stdout)
        self.assertIn("金融、货币与跨期经济", r_coarse.stdout)

    def test_split_seams_and_status_snapshot(self):
        plans = [
            "# 第1卷 卷一",
            "### 入卷条件",
            "开局身无分文。",
            "@* [文风] 短实句",
            "@1-6 [伤势-阿宁] 左腕扭伤",
            "@1-6 [声纹-阿宁] 阶段1·底层｜短句",
        ]
        scenes = []
        for i in range(1, 7):
            plans.append(f"## 第{i}章 题{i}\n起因：接第{i-1}章。\n行动：阿宁查第{i}条线索。\n结果：拿到证据{i}。\n追读：第{i}章悬念？")
            scenes.append(f"## 第{i}章 题{i}\n入场：阿宁进场{i}。\n场面：交锋{i}。\n情绪：紧绷{i}。\n信息：边界{i}。")

        # 1) 仅有细纲时 split 一次性切出 3 个无状态批次（每批 2 章）
        proj = self.make_project({
            "全书.md": "# 潮痕\n## 第1卷 1-6 卷一\n",
            "V001/细纲.md": "\n".join(plans) + "\n",
        }, "split_seams")
        out_dir = proj / "_batches"
        rs = self.run_inproc(proj, "split", "--volume", "1", "--size", "2", "--out-dir", str(out_dir))
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertIn("已导出 3 个无状态批次", rs.stdout)
        batch_files = sorted(out_dir.glob("*.md"))
        self.assertEqual([p.name for p in batch_files], ["V001_B01_0001-0002.md", "V001_B02_0003-0004.md", "V001_B03_0005-0006.md"])
        self.assertIn("入卷条件：开局身无分文。", batch_files[0].read_text(encoding="utf-8"))
        self.assertIn("上章结果：拿到证据2。", batch_files[1].read_text(encoding="utf-8"))

        # 2) 写入全部写法后 seams 仅抽取 2 处批间交界切口（2->3, 4->5）
        (proj / "V001/写法.md").write_text("\n".join(scenes) + "\n", encoding="utf-8")
        r_seams = self.run_inproc(proj, "seams", "--volume", "1", "--size", "2")
        self.assertEqual(r_seams.returncode, 0, r_seams.stderr)
        self.assertIn("共 2 处", r_seams.stdout)
        self.assertIn("接缝 第2章 → 第3章", r_seams.stdout)
        self.assertIn("接缝 第4章 → 第5章", r_seams.stdout)
        self.assertNotIn("接缝 第1章 → 第2章", r_seams.stdout)

        # 3) status --snapshot 自动输出活跃状态与上章锚点
        r_snap = self.run_inproc(proj, "status", "--snapshot")
        self.assertEqual(r_snap.returncode, 0, r_snap.stderr)
        self.assertIn("自动状态快照", r_snap.stdout)
        self.assertIn("[伤势-阿宁]左腕扭伤", r_snap.stdout)
        self.assertIn("上章锚点（第6章）：结果：拿到证据6。", r_snap.stdout)


class AssembleCLIE2ETest(_AssembleTestBase):
    """精炼 subprocess CLI 端到端测试：覆盖 5 子命令、退出码 0/1/2、只读目录写盘与 tiktoken stub。"""

    def test_e2e_subcommand_help_and_rejected_legacy_flags(self):
        r_top = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True)
        self.assertEqual(r_top.returncode, 0, r_top.stderr)
        for act in ("status", "context", "build", "check", "metrics"):
            self.assertIn(act, r_top.stdout)
        self.assertNotIn("--batch-size", r_top.stdout)

        r_ctx = self.run_cli(self.root, "context", "--help")
        self.assertEqual(r_ctx.returncode, 0)
        self.assertIn("--chapters FIRST LAST", r_ctx.stdout)
        self.assertNotIn("--volume", r_ctx.stdout)

    def test_e2e_status_build_check_lifecycle_and_idempotency(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        rs = self.run_cli(proj, "status")
        self.assertEqual(rs.returncode, 0, rs.stderr)
        self.assertIn("V001 计划3 细纲3 写法3 同步0 待同步", rs.stdout)

        rb = self.run_cli(proj, "build", "--volume", "1")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertIn("写入 3", rb.stdout)
        p1 = proj / "V001/写作包/第0001章.md"
        self.assertNotIn(b"\r\n", p1.read_bytes())

        rc = self.run_cli(proj, "check", "--volume", "1")
        self.assertEqual(rc.returncode, 0, rc.stderr)

    def test_e2e_context_subcommand(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
            "V002/细纲.md": BASE_V2_PLAN,
        })
        r = self.run_cli(proj, "context", "--chapters", "4", "4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("第2卷 在册之人 · 第4至4章", r.stdout)
        self.assertIn("上卷末章落笔：情绪：震惊而无退路。", r.stdout)
        self.assertIn("本批摘录", r.stderr)

    def test_e2e_build_next_pipeline(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": "## 第1章\n入场：阿宁视角。\n场面：核对存根。\n情绪：冷。\n信息：见针眼。\n",
        })
        r = self.run_cli(proj, "build", "--volume", "1", "--next", "2", "--allow-partial")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--- 下一批 context ---", r.stdout)
        self.assertIn("第1卷 无船的税 · 第2至3章", r.stdout)

    def test_e2e_metrics_subcommand_with_skill(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        r = self.run_cli(proj, "metrics", "--with-skill")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("离线估算", r.stdout)
        self.assertIn("静态 Skill Prompt 体检", r.stdout)
        self.assertIn("复用放大倍数", r.stdout)

    def test_e2e_conflict_and_extra_exit_code_1(self):
        proj = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章\n入场：a\n场面：b\n情绪：c\n信息：d\n",
        })
        self.assertEqual(self.run_inproc(proj, "build").returncode, 0)
        p1 = proj / "V001/写作包/第0001章.md"
        p1.write_text(p1.read_text(encoding="utf-8") + "手改\n", encoding="utf-8")
        rb = self.run_cli(proj, "build")
        self.assertEqual(rb.returncode, 1)
        self.assertIn("写入 0", rb.stdout)
        self.assertEqual(self.run_cli(proj, "check").returncode, 1)

    def test_e2e_arg_and_parse_errors_exit_code_2(self):
        # 缺必选 --chapters 优先于路径与 tiktoken 加载
        r_arg = self.run_cli(self.root / "NO_SUCH", "context", "--encoding", "nonexistent_enc")
        self.assertEqual(r_arg.returncode, 2)
        self.assertIn("--chapters", r_arg.stderr)

        proj_bad = self.make_project({"全书.md": "# 书名\n## 第1卷 1-1 卷一\n".encode("gbk")}, "gbk_e2e")
        r_gbk = self.run_cli(proj_bad, "status")
        self.assertEqual(r_gbk.returncode, 2)
        self.assertIn("编码错误", r_gbk.stderr)

    def test_e2e_atomic_write_no_corruption_on_readonly_dir(self):
        if os.name == "nt":
            # Windows 上目录 chmod 只读不影响文件创建，通过模拟 os.replace 失败验证原子性与旧包无损
            proj = self.make_project({
                "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
                "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
                "V001/写法.md": "## 第1章\n入场：旧版本\n场面：b\n情绪：c\n信息：d\n",
            })
            self.assertEqual(self.run_inproc(proj, "build").returncode, 0)
            dest = proj / "V001/写作包"
            p1 = dest / "第0001章.md"
            before = p1.read_bytes()
            (proj / "V001/写法.md").write_text("## 第1章\n入场：新版本\n场面：b\n情绪：c\n信息：d\n", encoding="utf-8")
            with mock.patch.object(assemble.os, "replace", side_effect=PermissionError("readonly")):
                r = self.run_inproc(proj, "build")
            self.assertEqual(r.returncode, 2)
            self.assertEqual(p1.read_bytes(), before)
            self.assertEqual(list(dest.glob("*.tmp")), [])
            return
        if os.geteuid() == 0:
            self.skipTest("root ignores directory write permissions")
        proj = self.make_project({
            "全书.md": "# 书名\n## 第1卷 1-1 卷一\n",
            "V001/细纲.md": "## 第1章 一\n起因：a\n行动：b\n结果：c\n追读：d\n",
            "V001/写法.md": "## 第1章\n入场：旧版本\n场面：b\n情绪：c\n信息：d\n",
        })
        self.assertEqual(self.run_inproc(proj, "build").returncode, 0)
        dest = proj / "V001/写作包"
        p1 = dest / "第0001章.md"
        before = p1.read_bytes()
        (proj / "V001/写法.md").write_text("## 第1章\n入场：新版本\n场面：b\n情绪：c\n信息：d\n", encoding="utf-8")
        dest.chmod(stat.S_IRUSR | stat.S_IXUSR)
        try:
            r = self.run_cli(proj, "build")
            self.assertEqual(r.returncode, 2)
            self.assertEqual(p1.read_bytes(), before)
            self.assertEqual(list(dest.glob("*.tmp")), [])
        finally:
            dest.chmod(stat.S_IRWXU)

    def test_e2e_tiktoken_stub_and_missing_module(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        stub_dir = self.root / "_stub"
        stub_dir.mkdir()
        (stub_dir / "tiktoken.py").write_text(
            "class E:\n"
            "  def __init__(self, n): self.name = n\n"
            "  def encode_ordinary(self, s): return list(s)\n"
            "def get_encoding(n): return E(n)\n",
            encoding="utf-8",
        )
        env_stub = {**os.environ, "PYTHONPATH": str(stub_dir)}
        r1 = self.run_cli(proj, "status", "--volume", "1", "--encoding", "stub_enc", env=env_stub)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("stub_enc 预计成品 3 包", r1.stdout)
        r2 = self.run_cli(proj, "metrics", "--volume", "1", "--encoding", "stub_enc", env=env_stub)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("stub_enc 精确计数", r2.stdout)

        block_dir = self.root / "_block"
        block_dir.mkdir()
        (block_dir / "tiktoken.py").write_text("raise ModuleNotFoundError('no tiktoken')\n", encoding="utf-8")
        env_block = {**os.environ, "PYTHONPATH": str(block_dir)}
        r3 = self.run_cli(proj, "status", "--volume", "1", "--encoding", "o200k_base", env=env_block)
        self.assertEqual(r3.returncode, 2)
        self.assertIn("无法加载计数器", r3.stderr)

    def test_e2e_sequential_cross_volume_check_zero(self):
        proj = self.make_project({
            "全书.md": BASE_BOOK,
            "V001/细纲.md": BASE_V1_PLAN,
            "V001/写法.md": BASE_V1_SCENE,
        })
        self.assertEqual(self.run_inproc(proj, "build", "--volume", "1").returncode, 0)
        (proj / "V002").mkdir()
        (proj / "V002/细纲.md").write_text(
            "\n".join(f"## 第{i}章 题{i}\n起因：a\n行动：b\n结果：c\n追读：d\n" for i in range(4, 7)),
            encoding="utf-8",
        )
        (proj / "V002/写法.md").write_text(
            "\n".join(f"## 第{i}章\n入场：a\n场面：b\n情绪：c\n信息：d\n" for i in range(4, 7)),
            encoding="utf-8",
        )
        self.assertEqual(self.run_cli(proj, "build", "--volume", "2").returncode, 0)
        rc = self.run_cli(proj, "check")
        self.assertEqual(rc.returncode, 0, rc.stdout + rc.stderr)
        self.assertNotIn("## 成文自检", (proj / "V001/写作包/第0001章.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
