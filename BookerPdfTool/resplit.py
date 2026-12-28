import argparse
import logging
import os
import traceback
from os import path
from concurrent.futures import Future, ThreadPoolExecutor
from typing import List, Optional, Tuple

from .resplit_agent import ResplitAgent
from .resplit_models import *
from .util import (
    read_text,
    write_yaml_model,
)

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s][%(name)s][%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)


class ResplitOrchestrator:
    """把一个目录下的多个 Markdown 文件合并后按六步流水线分章。

    与 PDFOcrOrchestrator 不同，这里不依赖 PDF/OCR，只消费现成的 md 文件：

        收集 md → 读取 → '\\n\\n' 连接 → 六步分章 → 删除原文件 → 写出

    六步算法全部在 ResplitAgent，本类只负责文件收集、窗口并行、
    结果合并、切分落盘与删除原文件。
    """

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.agent: ResplitAgent = ResplitAgent(args)
        self.pool: ThreadPoolExecutor = \
            ThreadPoolExecutor(max(getattr(args, 'threads', 8), 1))
        self._hdls: List[Future] = []

    # ── 线程池工具 ────────────────────────────────

    def _submit(self, fn, *a, **kw) -> None:
        self._hdls.append(self.pool.submit(fn, *a, **kw))

    def _collect(self, res_callback=None) -> None:
        for h in self._hdls:
            r = h.result()
            if res_callback:
                res_callback(r)
        self._hdls = []

    # ── 各步骤 ────────────────────────────────────

    def step_collect_md(self, root: str, recur: bool) -> List[str]:
        """[1] 收集目录下的 md 文件并排序。recur 为真时递归子目录。"""
        excludes = ['README.md', 'SUMMARY.md']
        if recur:
            fnames = [
                path.join(dirpath, f)
                for dirpath, _, files in os.walk(root)
                for f in files
                if f.lower().endswith('.md')
            ]
        else:
            fnames = [
                path.join(root, f)
                for f in os.listdir(root)
                if f.lower().endswith('.md')
            ]
        fnames = [
            f for f in fnames 
            if path.basename(f) not in excludes
        ]
        fnames.sort()
        return fnames

    def step_read(self, fnames: List[str]) -> List[Tuple[str, str]]:
        """[2] 读取全部 md 内容。返回 [(路径, 内容)]。"""
        return [(f, read_text(f) or '') for f in fnames]

    def step_join(self, items: List[Tuple[str, str]]) -> str:
        """[3] 用 '\\n\\n' 连接各文件内容。跳过空文件（仍会被删除）。"""
        parts = [(f, md) for f, md in items if md and md.strip()]
        skipped = [f for f, md in items if not (md and md.strip())]
        for f in skipped:
            logger.info(f'[3] 跳过空文件 {f}')
        return '\n\n'.join(md for _, md in parts)

    def step_signals(self, lines_obj) -> List[SplitSignal]:
        """[4] Step1 正则信号提取。"""
        signals = self.agent.extract_signals(lines_obj).signals
        logger.info(f'[4.1] 正则信号 {len(signals)} 条')
        return signals

    def _tr_window(self, part, signals) -> List[InitialChapter]:
        """线程任务：单窗口内的 split → check_split → judge_split。"""
        return self.agent.initial_split(part, signals=signals)

    def step_initial_split(
        self, lines_obj, signals,
    ) -> List[InitialChapter]:
        """[5] Step2 并行分窗口提名边界，按行号去重合并。

        每个窗口只携带落在窗口行号内的 signals；跨窗口重复提名按
        start_line 去重，保留 boundary_confidence 高者。
        """
        limit = max(getattr(self.args, 'split_limit', 3000), 1)
        overlap = max(getattr(self.args, 'split_overlap', 50), 0)
        threads = max(getattr(self.args, 'threads', 8), 1)
        step = max(limit - overlap, 1)
        valid_nos = {l['no'] for l in lines_obj}
        best = {}

        def res_callback(chs):
            for ch in (chs or []):
                if ch.start_line not in valid_nos:
                    logger.warn(f'[5.2] 丢弃编造行号 {ch.start_line}')
                    continue
                old = best.get(ch.start_line)
                if old is None or ch.boundary_confidence > old.boundary_confidence:
                    best[ch.start_line] = ch

        for i in range(0, len(lines_obj), step):
            part = lines_obj[i: i + limit]
            window_nos = {l['no'] for l in part}
            window_signals = [s for s in signals if s.line_no in window_nos]
            self._submit(self._tr_window, part, window_signals)
            if len(self._hdls) > threads:
                self._collect(res_callback)
        self._collect(res_callback)

        starts = sorted(best.values(), key=lambda c: c.start_line)
        last_no = len(lines_obj) - 1
        orig = [c.start_line for c in starts]
        for i, ch in enumerate(starts):
            ch.chapter_id = i
            ch.end_line = (orig[i + 1] - 1) if i + 1 < len(orig) else last_no
            ch.end_line = max(ch.end_line, ch.start_line)
        if starts and orig[0] > 0:
            logger.info(f'[5.2] 首章前的 {orig[0]} 行并入首章')
            starts[0].start_line = 0
        logger.info(f'[5.2] 初步分章 {len(starts)} 章')
        return starts

    def step_numbering(self, lines_obj, chapters, signals):
        """[6] Step3 众数 + Step4 规则定号。返回 (modes, seq)。"""
        modes = self.agent.estimate_number_modes(lines_obj, chapters, signals)
        seq = self.agent.fill_chapter_numbers(chapters, modes, signals)
        logger.info(
            f'[6.4] 最终 {len(seq.chapters)} 章，'
            f'合并 {sum(1 for d in seq.decisions if d.action == "merge_prev")} 次，'
            f'跳号 {sum(1 for d in seq.decisions if d.action == "gap")} 次'
        )
        return modes, seq

    def step_review(self, lines_obj, chapters, decisions, signals):
        """[7] Step5 编号冲突复核。返回 (reviews, final_chapters)。"""
        reviews = self.agent.review_numbers(
            lines_obj, chapters, decisions, signals,
        )
        final_chapters = self.agent.apply_review_policy(
            chapters, reviews, signals,
        )
        return reviews, final_chapters

    def step_repair(self, lines, chapters) -> List[RepairPatch]:
        """[8] Step6 标题修复。默认只生成补丁（dry-run）。"""
        # 传完整文本而非截断的 lines_obj，否则补丁 old_text 与新文本对不上，
        # 应用时会误判"原文已变"而跳过。
        lines_full = [{'no': i, 'line': l} for i, l in enumerate(lines)]
        repairs = self.agent.repair_titles(lines_full, chapters).patches
        logger.info(f'[8.6] 生成修复补丁 {len(repairs)} 条')
        return repairs

    def step_apply_repairs(self, lines, patches) -> List[str]:
        """[8b] 按补丁修改 lines。只处理 insert_number / downgrade_heading。"""
        for p in patches:
            if p.action not in ('insert_number', 'downgrade_heading'):
                continue
            if not 0 <= p.line_no < len(lines):
                logger.warn(f'[8.6] 补丁行号 {p.line_no} 越界，跳过')
                continue
            old = lines[p.line_no]
            if p.old_text and old.strip() != p.old_text.strip():
                logger.warn(f'[8.6] 行 {p.line_no} 原文已变，跳过补丁')
                continue
            logger.debug(f'[8.6] {p.action} {p.line_no}：{old} => {p.new_text}')
            lines[p.line_no] = p.new_text
        return lines

    def step_remove_originals(self, fnames: List[str]) -> None:
        """[9] 删除原先的 md 文件。内容已在内存中，删除安全。"""
        for f in fnames:
            try:
                os.remove(f)
                logger.info(f'[9] 删除 {f}')
            except OSError as e:
                logger.warn(f'[9] 删除 {f} 失败：{e}')

    def step_write(self, root: str, chs: List[str]) -> List[str]:
        """[10] 写出 {目录名称}_{序号}.md。序号按总章数补零以便排序。"""
        dirname = path.basename(path.abspath(root)) or 'resplit'
        width = len(str(len(chs)))
        fnames = []
        for i, ch in enumerate(chs):
            fname = path.join(
                root, f'{dirname}_{str(i).zfill(width)}.md'
            )
            open(fname, 'w', encoding='utf8').write(ch)
            fnames.append(fname)
            logger.debug(f'[10] {fname}')
        logger.info(f'[10] 写出 {len(fnames)} 个章节文件到 {root}')
        return fnames

    def step_save_result(self, result: FinalChapterSplitResult) -> str:
        """[11] 落盘诊断结果，便于人工复核编号来源。"""
        fname = path.join(self.agent.asset_dir, 'split_result.yaml')
        write_yaml_model(fname, result)
        return fname

    # ── 主流程 ────────────────────────────────────

    def run(self) -> None:
        if getattr(self.args, 'apply_repair', False) and \
           not getattr(self.args, 'repair', False):
            logger.warn('--apply-repair 需要配合 --repair，已自动关闭')
            self.args.apply_repair = False

        root = self.args.dirname
        if not path.isdir(root):
            logger.fatal(f'目录不存在：{root}')
            return

        # 1~3 收集、读取、连接
        fnames = self.step_collect_md(root, self.args.recur)
        if not fnames:
            logger.fatal(f'{root} 下没有 md 文件')
            return
        logger.info(f'[1] 收集到 {len(fnames)} 个 md 文件')
        items = self.step_read(fnames)
        md = self.step_join(items)
        if not md.strip():
            logger.fatal('连接后内容为空')
            return

        lines = md.split('\n')
        lines_obj = [
            {'no': i, 'line': l[:50] + '...' if len(l) > 50 else l}
            for i, l in enumerate(lines)
        ]

        # 4 Step1 信号
        signals = self.step_signals(lines_obj)

        # 5 Step2 初步分章
        chapters = self.step_initial_split(lines_obj, signals)
        if not chapters:
            logger.warn('[5.2] 未识别到章节，全文作为一章')
            final_chapters = [InitialChapter(
                chapter_id=0, start_line=0, end_line=len(lines) - 1,
                title_line=0, title_text=lines[0] if lines else '',
            )]
            modes, seq = [], self.agent.fill_chapter_numbers(
                final_chapters, [], signals,
            )
            reviews, final_chapters = self.step_review(
                lines_obj, seq.chapters, seq.decisions, signals,
            )
            repairs = []
        else:
            # 6 Step3 + Step4
            modes, seq = self.step_numbering(lines_obj, chapters, signals)
            # 7 Step5
            reviews, final_chapters = self.step_review(
                lines_obj, seq.chapters, seq.decisions, signals,
            )
            # 8 Step6（可选）
            repairs = []
            if getattr(self.args, 'repair', False):
                repairs = self.step_repair(lines, final_chapters)
                if getattr(self.args, 'apply_repair', False):
                    lines = self.step_apply_repairs(lines, repairs)
                    logger.info('[8.6] 已应用修复补丁')

        # 切分
        chs = [
            '\n'.join(lines[ch.start_line: ch.end_line + 1])
            for ch in final_chapters
        ]
        if not chs:
            logger.warn('切分结果为空，保留原文件')
            return

        # 9~11 删除原文件、写出、落盘诊断
        self.step_remove_originals(fnames)
        self.step_write(root, chs)
        self.step_save_result(FinalChapterSplitResult(
            chapters=final_chapters,
            signals=signals,
            modes=modes,
            decisions=seq.decisions,
            reviews=reviews.reviews,
            repairs=repairs,
            diagnostics={
                'source_files': fnames,
                'signal_count': len(signals),
                'initial_chapter_count': len(chapters),
                'final_chapter_count': len(final_chapters),
                'merge_count': sum(
                    1 for d in seq.decisions if d.action == 'merge_prev'
                ),
                'gap_numbers': [
                    d.final_number for d in seq.decisions if d.action == 'gap'
                ],
                'inferred_count': sum(1 for c in final_chapters if c.inferred),
                'review_conflict_count': len(reviews.reviews),
            },
        ))
        logger.info(f'[*] 处理完毕，共 {len(chs)} 章')


# ── 入口 ─────────────────────────────────────────


def resplit(args: argparse.Namespace) -> None:
    if args.debug:
        logger.setLevel(logging.DEBUG)
        from .openai import logger as oai_logger
        oai_logger.setLevel(logging.DEBUG)
    # 缓存目录：ResplitAgent 默认 asset_dir = args.dir/asset
    args.dir = args.dirname
    try:
        ResplitOrchestrator(args).run()
    except KeyboardInterrupt:
        raise
    except:
        logger.warn(traceback.format_exc())


def reg_subparser(subparsers):
    parser = subparsers.add_parser(
        "resplit",
        help="合并目录下的 Markdown 并按六步流水线重新分章",
    )
    parser.add_argument("dirname", help="含 md 文件的目录")
    parser.add_argument("-rc", "--recur", action='store_true',
                        help="递归子目录（默认不递归）")
    parser.add_argument("-sl", "--split-limit", type=int, default=3000,
                        help="分章的分块大小上限")
    parser.add_argument("-so", "--split-overlap", type=int, default=50,
                        help="分章的分块重叠大小")
    parser.add_argument("-t", "--threads", type=int, default=8,
                        help="分章线程数")
    parser.add_argument("--repair", action='store_true',
                        help="生成章节标题修复补丁（dry-run）")
    parser.add_argument("--apply-repair", action='store_true',
                        help="应用修复补丁，需配合 --repair")
    parser.set_defaults(func=resplit)