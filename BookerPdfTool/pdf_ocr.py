import base64
import gc
import argparse
import logging
import traceback
import copy
import numpy as np
from io import BytesIO
from os import path
import re
import os
import hashlib
import shutil
import yaml
from pdf_oxide.pdf_oxide import PdfDocument, Page as PdfPage
import functools
import cv2
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, ProcessPoolExecutor
from typing import Any, Callable, Iterator, List, Optional, Tuple
import json
import json_repair
import tqdm
from imgyaso.quant import pngquant
from pydantic import BaseModel, parse_obj_as
from .clean_heading import clean_md_llm
from .pdf_ocr_pmt import *
from .pdf_ocr_models import *
from .resplit_models import *
from .tomd import tomd
from .util import (
    extname,
    to_kebab,
    ext_code_block,
    ext_cont_block,
    render_prompt,
    malloc_trim_linux,
    read_yaml_model,
    write_yaml_model,
    get_md_title,
)
from .pdf_ocr_agent import PdfOcrAgent
from .openai import logger as oai_logger
logging.basicConfig(
    level=logging.INFO, 
    format='[%(asctime)s][%(name)s][%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

def _corp_img(img: bytes, bbox: List[float]) -> bytes:
    xmin, ymin, xmax, ymax = bbox
    fmt_bytes = isinstance(img, bytes)
    if fmt_bytes:
        img = cv2.imdecode(
            np.frombuffer(img, np.uint8),
            cv2.IMREAD_UNCHANGED
        )
    h, w = img.shape[0], img.shape[1]
    xmin = int(w * xmin)
    xmax = int(w * xmax)
    ymin = int(h * ymin)
    ymax = int(h * ymax)
    img_pt = img[ymin:ymax + 1, xmin: xmax + 1]
    if 0 in img_pt.shape:
        img_pt = np.full([1, 1, 3], 255, np.uint8)
    if fmt_bytes:
        img_pt = bytes(cv2.imencode(
            '.png', img_pt,
            [cv2.IMWRITE_PNG_COMPRESSION, 9]
        )[1])
    return img_pt

# ── Agent 类 ─────────────────────────────────────


from .pdf_ocr_agent import PdfOcrAgent
from .pdf_ocr_agent import PdfOcrSplitAgent



# ── 编排器 ───────────────────────────────────────


class PDFOcrOrchestrator:
    """编排整个 PDF OCR 流水线。

    流水线步骤之间通过参数和返回值传递数据，
    实例属性仅存放 agents 和线程池基础设施，
    所有路径由 run() 计算并通过参数传递。
    """

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args

        # ── Agent ──
        self.agent: PdfOcrAgent = PdfOcrAgent(args)
        self.split_agent: PdfOcrSplitAgent = PdfOcrSplitAgent(args)

        # ── 线程池基础设施 ──
        self.pool: Optional[ThreadPoolExecutor] = \
            ThreadPoolExecutor(self.args.page_threads)
        self._hdls: List[Future] = []
        self.paths = self.agent.resolve_paths(self.args)



    # ── 线程池工具 ────────────────────────────────

    def _submit(self, fn: Callable, *args: Any, **kwargs: Any) -> None:
        """提交线程池任务。"""
        h = self.pool.submit(fn, *args, **kwargs)
        self._hdls.append(h)

    def _collect_hdls(self, res_callback: Optional[Callable] = None) -> None:
        """等待所有已提交任务完成并清空。
        on_done: 每个子线程完成后在主线程中调用的回调。
        """
        for h in self._hdls:
            r = h.result()
            if res_callback: res_callback(r)
        self._hdls = []

    # ── 主线程写入 ──────────────────────────────────

    # ── 线程池任务 ────────────────────────────────

    # pdf_oxide 的 Page.render() 在线程池并发调用会触发
    # PyBorrowMutError（pdf_oxide 0.3.78 的 GIL 处理缺陷），
    # 因此渲染统一放在主线程完成，工作线程只消费渲染出的字节。

    def _render_page(self, doc: PdfDocument, pgno: int) -> bytes:
        """主线程渲染指定页为 PNG 字节。"""
        return doc[pgno].render(self.args.dpi, 'png')

    def _tr_ocr_page(
        self,
        oxide_page: PdfPage,
        page: Page,
        rendered_img: Optional[bytes] = None,
        is_scanned: bool = False,
    ) -> None:
        logger.debug(f'[3] 识别页码 {page.pgno + 1}')
        if is_scanned:
            # rendered_img 由主线程预渲染（render 不可并发）
            img = rendered_img
            img = pngquant(img)
            page.md = self.agent.ocr(img=img)
            del img
        else:
            img_dir = self.paths['img_dir']
            html = oxide_page.html(
                include_images=True,
                embed_images=False,
                image_output_dir=img_dir,
            )
            page.md = tomd(html)
            page.md = re.sub(
                r'!\[(.*?)\]\((.+?)\)',
                lambda m: f'![{m.group(1)}](img/{path.basename(m.group(2))})',
                page.md
            )
            for img_fname in re.findall(r'!\[.*?\]\(img/(.+?)\)', page.md):
                img_fname = path.join(img_dir, img_fname)
                img_data = open(img_fname, 'rb').read()
                img_data = pngquant(img_data)
                open(img_fname, 'wb').write(img_data)
        gc.collect()
        malloc_trim_linux()
        logger.debug(f'[3] 识别页码 {page.pgno + 1} 完成')


    def _tr_proc_img(
        self,
        page: Page,
        pdf_hash: str,
        rendered_img: Optional[bytes] = None,
    ) -> None:
        logger.debug(f'[4] 处理图像 {page.pgno}')
        img_dir = self.paths['img_dir']
        md = page.md
        pgno = page.pgno
        ms = list(re.finditer(
            r'!\[.*?\]\('
            r'bbox=\[(\d+\.\d+),\x20(\d+\.\d+),'
            r'\x20(\d+\.\d+),\x20(\d+\.\d+)\]'
            r'\)',
            md
        ))
        if not ms:
            page.img_proc = True
            return

        img = rendered_img
        for j, m in enumerate(ms):
            bbox = [
                float(m.group(1)), float(m.group(2)),
                float(m.group(3)), float(m.group(4)),
            ]
            img_pt = _corp_img(img, bbox)
            img_pt = pngquant(img_pt)
            img_fname = f'{pdf_hash}_{pgno}_{j}.png'
            img_ffname = path.join(img_dir, img_fname)
            logger.debug(f'[5] {img_ffname}')
            open(img_ffname, 'wb').write(img_pt)
            md = md.replace(m.group(), f'![](img/{img_fname})')
            page.md = md
        page.img_proc = True

    def _tr_group_page(self, group: Group) -> None:
        logger.debug(f'[5] 处理页面合并')
        text = '\n\n'.join(group.raw)
        group.md = self.agent.post_proc(text=text)
        if self.args.trans:
            group.mdcn = self.agent.translate(text=group.md)
        else:
            group.mdcn = group.md

    def _tr_merge_group(self, prev_group: Group, group: Group) -> None:
        logger.debug(f'[6] 处理分组合并')
        prev_line = prev_group.mdcn.strip()
        next_line = group.mdcn.strip()
        m_prev = re.search(r'^.+?\Z', prev_line, flags=re.M)
        m_next = re.search(r'\A.+?$', next_line, flags=re.M)
        if m_prev and m_next:
            prev = m_prev.group()
            next = m_next.group()
            group.merge = self.agent.merge(
                prev_line=prev, next_line=next,
            )
        else:
            group.merge = 0

    # ── 流水线各步骤 ──────────────────────────────
    #
    # 数据流：
    #   load_pdf  → (doc, pdf_hash)
    #   init_meta(doc) → res
    #   ocr_pages(doc, res)        — 原地修改 pages.md
    #   process_images(doc, res, pdf_hash) — 原地修改 pages.md / img_proc
    #   group_pages(res)           — 填充 res.groups
    #   merge_groups(res)          — 原地修改 groups.merge
    #   build_full_text(res) → (full_text, name_cn)
    #   fix_toc(full_text, res) → full_text
    #   write_output(full_text, name_cn) → None

    def load_pdf(self) -> Tuple[PdfDocument, str]:
        """[1] 加载 PDF 文件。返回 (doc, pdf_hash)。"""
        logger.info(f'[1] 加载 {self.args.fname}')
        pdf = open(self.args.fname, 'rb').read()
        pdf_hash = hashlib.md5(pdf).hexdigest()
        doc = PdfDocument.from_bytes(pdf)
        return doc, pdf, pdf_hash

    def init_page(self, doc: PdfDocument) -> List[Page]:
        """[2] 加载或初始化 meta.yaml。返回 Meta。"""
        page_fname = self.paths['page_fname']
        logger.info(f'[2] 初始化 {page_fname}')
        pages = read_yaml_model(page_fname, List[Page])
        if pages: return pages
        pages = [Page(pgno=i) for i in range(len(doc))]
        write_yaml_model(page_fname, pages)
        return pages

    def ocr_pages(
        self, doc: PdfDocument, pdf_data: bytes,
        pages: List[Page], 
    ) -> None:
        """[3] VLM 识别每页图像。原地填充 pages.md。"""
        logger.info('[3] 识别图像')
        page_fname = self.paths['page_fname']
        save_step = max(min(len(pages) // 5, 100), 1)
        for i, pg in enumerate(tqdm.tqdm(pages)):
            if not pg.md:
                oxide_page = doc[pg.pgno]
                # 主线程判断是否扫描件（is_scanned_page 仅读 text/images，可并发安全）
                # 与渲染，避免工作线程并发调用 render 触发 PyBorrowMutError。
                is_scanned = self.args.force_ocr or is_scanned_page(
                    oxide_page, self.args.text_thres, self.args.img_thres,
                )
                rendered_img = doc[pg.pgno].render(self.args.dpi, 'png') if is_scanned else None
                self._submit(
                    self._tr_ocr_page, oxide_page, pg, rendered_img, is_scanned,
                )
                if len(self._hdls) > self.args.page_threads:
                    self._collect_hdls()
            if i % save_step == 0:
                write_yaml_model(page_fname, pages)
        self._collect_hdls()
        write_yaml_model(page_fname, pages)

    def process_images(
        self, doc: PdfDocument, pages: List[Page], 
        pdf_hash: str,
    ) -> None:
        """[4] 裁切并保存页面中的插图。原地填充 pages.md/img_proc。"""
        logger.info('[4] 处理图片')
        page_fname = self.paths['page_fname']        
        img_dir = self.paths['img_dir']
        os.makedirs(img_dir, exist_ok=True)
        save_step = max(min(len(pages) // 5, 100), 1)
        for i, pg in enumerate(tqdm.tqdm(pages)):
            if not pg.img_proc:
                # 仅当页内存在 bbox 插图时才在主线程渲染，避免并发 render
                has_bbox = bool(re.search(
                    r'!\[.*?\]\('
                    r'bbox=\[(\d+\.\d+),\x20(\d+\.\d+),'
                    r'\x20(\d+\.\d+),\x20(\d+\.\d+)\]'
                    r'\)',
                    pg.md,
                ))
                rendered_img = doc[pg.pgno].render(self.args.dpi, 'png') if has_bbox else None
                self._submit(
                    self._tr_proc_img, pg, pdf_hash, rendered_img,
                )
                if len(self._hdls) > self.args.page_threads:
                   self._collect_hdls() 
            if i % save_step == 0:
                write_yaml_model(page_fname, pages)
        self._collect_hdls()
        write_yaml_model(page_fname, pages)

    def group_pages(self, pages: List[Page]) -> List[Group]:
        """[5] 按长度分组，后处理 + 翻译。填充 res.groups。"""
        logger.info('[5] 处理页间合并')
        group_fname = self.paths['group_fname']
        groups = read_yaml_model(group_fname, List[Group])
        if not groups:
            groups = mkgroups(pages, self.args)
            write_yaml_model(group_fname, groups)

        save_step = max(min(len(groups) // 5, 100), 1)
        for i, g in enumerate(tqdm.tqdm(groups)):
            if not (g.md and g.mdcn):
                self._submit(
                    self._tr_group_page, g,
                )
                if len(self._hdls) > self.args.page_threads:
                    self._collect_hdls()
            if i % save_step == 0:
                write_yaml_model(group_fname, groups)
        self._collect_hdls()
        write_yaml_model(group_fname, groups)
        return groups

    def merge_groups(self, groups: List[Group]) -> None:
        """[6] 判断组间是否需要合并。过滤并原地填充 groups.merge。"""
        logger.info('[6] 处理组间合并')
        group_fname = self.paths['group_fname']
        save_step = max(min(len(groups) // 5, 100), 1)
        for i, g in enumerate(tqdm.tqdm(groups)):
            if not (i == 0 or g.merge != -1):
                self._submit(
                    self._tr_merge_group, groups[i - 1], g,
                )
                if len(self._hdls) > self.args.page_threads:
                    self._collect_hdls()
            if i % save_step == 0:
                write_yaml_model(group_fname, groups)
        self._collect_hdls()
        write_yaml_model(group_fname, groups)

    def build_full_text(self, groups: List[Group]) -> Tuple[str, str]:
        """[6+] 拼接全文，可选清理与标题翻译。返回 (full_text, name_cn)。"""
        name = self.paths['name']
        full_text = ''
        for i, g in enumerate(groups):
            logger.debug(f'[6] 生成全文 {i}')
            if g.merge != 1:
                full_text += '\n\n'
            full_text += g.mdcn

        name_cn = ''
        if self.args.clean:
            full_text = clean_md_llm(full_text, self.args)
            name_cn = self.agent.trans_title(title=name)
            full_text = f'# {name_cn}\n\n{full_text}'

        return full_text, name_cn

    def fix_toc(self, full_text: str) -> str:
        """[7] 修正目录层级。返回修正后的 full_text。"""
        logger.info('[7] 修正目录')
        toc_fname = self.paths['toc_fname']
        toc_chgs: TocChanges = read_yaml_model(toc_fname, TocChanges)
        lines = full_text.split('\n')
        if not toc_chgs:
            toc = []
            for i, l in enumerate(lines):
                m = re.search(r'^(#+)\x20+(.+?)$', l)
                if not m: continue
                level = len(m.group(1))
                text = m.group(2)
                toc.append({'line': i, 'level': level, 'text': text})
            toc_chgs = self.agent.fix_toc(toc=toc)
            write_yaml_model(toc_fname, toc_chgs)
        for it in toc_chgs.level_changes:
            before = '#' * it.before
            after = '#' * it.after
            logger.debug(f'[7] {it.line}：{before} => {after}')
            lines[it.line] = lines[it.line].replace(before, after)
        for it in toc_chgs.text_changes:
            logger.debug(f'[7] {it.line}：{it.before} => {it.after}')
            lines[it.line] = lines[it.line].replace(it.before, it.after)
        return '\n'.join(lines)

    def write_output_split(
        self, chs: List[str], name_cn: str,
    ):
        assert self.args.split
        name = self.paths['name']
        slug = self.paths['slug']
        pj_dir = self.paths['pj_dir']
        summary_fname = self.paths['summary_fname']
        readme_fname = self.paths['readme_fname']

        l = len(str(len(chs)))
        for i, c in enumerate(chs):
            ch_fname = path.join(pj_dir, slug + '_' + str(i).zfill(l) + '.md')
            logger.debug(f'[8] {ch_fname}')
            open(ch_fname, 'w', encoding='utf8').write(c)

        if self.args.mkdir:
            if not name_cn:
                name_cn = self.agent.trans_title(title=name)
            logger.info('[8] 写入 README.md')
            readme = render_prompt(README_TMPL, name=name, name_cn=name_cn)
            open(readme_fname, 'w', encoding='utf8') \
                .write(readme)

            logger.info('[8] 写入 SUMMARY.md')
            toc = [f'+   [{name_cn}](README.md)']
            for i, ch in enumerate(chs):
                title, _ = get_md_title(ch)
                if not title: continue
                ch_fname = slug + '_' + str(i).zfill(l) + '.md'
                toc.append(f'+   [{title}]({ch_fname})')
            summary = '\n'.join(toc)
            open(summary_fname, 'w', encoding='utf8') \
                .write(summary)


    def write_output(
        self, chs: List[str], name_cn: str,
    ) -> None:
        """[8] 写入 md / README / SUMMARY。"""
        assert not self.args.split
        md_fname = self.paths['md_fname']
        logger.info(f'[8] 写入 {md_fname}')
        name = self.paths['name']
        slug = self.paths['slug']
        pj_dir = self.paths['pj_dir']
        summary_fname = self.paths['summary_fname']
        readme_fname = self.paths['readme_fname']

        open(md_fname, 'w', encoding='utf8') \
            .write(chs[0])

        if self.args.mkdir:
            if not name_cn:
                name_cn = self.agent.trans_title(title=name)

            logger.info('[8] 写入 README.md')
            readme = render_prompt(README_TMPL, name=name, name_cn=name_cn)
            open(readme_fname, 'w', encoding='utf8') \
                .write(readme)

            logger.info('[8] 写入 SUMMARY.md')
            toc = [
                f'+   [{name_cn}](README.md)',
                f'+   [{name_cn}]({slug}.md)',
            ]
            open(summary_fname, 'w', encoding='utf8') \
                .write('\n'.join(toc))

    def _tr_ch_split_llm(self, lines, args, signals=None):
        starts = self.split_agent.split(lines, signals=signals)
        checks = self.split_agent.check_split(lines, starts, signals=signals)
        judges = self.split_agent.judge_split(lines, starts, checks, signals=signals)
        return judges

    def _parallel_initial_split(self, lines_obj, signals):
        """[6.2] 并行调用 split/check/judge，窗口内过滤 signals，按行号去重排序。

        每个窗口只携带落在窗口行号内的 signals；跨窗口重复提名按 `no`
        去重，保留 confidence 高者。LLM 编造的行号（不在输入行号集合内）
        一律丢弃。
        """
        valid_nos = {l['no'] for l in lines_obj}
        step = max(self.args.split_limit - self.args.split_overlap, 1)
        best = {}

        def res_callback(r):
            for a in (r.chapter_starts or []):
                if a.no not in valid_nos:
                    logger.warn(f'[6.2] 丢弃编造行号 {a.no}')
                    continue
                old = best.get(a.no)
                if old is None or a.confidence > old.confidence:
                    best[a.no] = a

        for i in range(0, len(lines_obj), step):
            part = lines_obj[i: i + self.args.split_limit]
            window_nos = {l['no'] for l in part}
            window_signals = [s for s in signals if s.line_no in window_nos]
            self._submit(
                self._tr_ch_split_llm, part, self.args, window_signals,
            )
            if len(self._hdls) > self.args.page_threads:
                self._collect_hdls(res_callback)
        self._collect_hdls(res_callback)
        return sorted(best.values(), key=lambda a: a.no)

    def _build_chapters_from_starts(self, starts, lines_obj, lines):
        """把 chapter_starts 转成 InitialChapter 列表。

        首章 start_line 之前的内容（前言/序言等）并入首章，避免丢文本。
        """
        valid_nos = {l['no'] for l in lines_obj}
        accs = sorted(
            [a for a in starts if a.no in valid_nos],
            key=lambda a: a.no,
        )
        if not accs:
            return []
        last_no = len(lines) - 1
        chapters: List[InitialChapter] = []
        for i, a in enumerate(accs):
            end = accs[i + 1].no - 1 if i + 1 < len(accs) else last_no
            start = max(a.no, 0)
            if i == 0 and start > 0:
                logger.info(f'[6.2] 首章前的 {start} 行并入首章')
                start = 0
            chapters.append(InitialChapter(
                chapter_id=len(chapters),
                start_line=start,
                end_line=max(end, start),
                title_line=a.no,
                title_text=lines[a.no] if 0 <= a.no <= last_no else '',
                boundary_confidence=a.confidence,
            ))
        return chapters

    def _apply_repairs(self, lines, patches):
        """按补丁修改 lines，只处理 insert_number / downgrade_heading。"""
        for p in patches:
            if p.action not in ('insert_number', 'downgrade_heading'):
                continue
            if not 0 <= p.line_no < len(lines):
                logger.warn(f'[6.6] 补丁行号 {p.line_no} 越界，跳过')
                continue
            old = lines[p.line_no]
            if p.old_text and old.strip() != p.old_text.strip():
                logger.warn(f'[6.6] 行 {p.line_no} 原文已变，跳过补丁')
                continue
            logger.debug(f'[6.6] {p.action} {p.line_no}：{old} => {p.new_text}')
            lines[p.line_no] = p.new_text
        return lines

    def _split_chapters(self, md):
        """[6] 六步分章流水线。算法在 ResplitAgent，编排在 Orchestrator。"""
        logger.info('[6] 分章节')
        chs_fname = self.paths['chs_fname']
        result_fname = path.join(self.paths['meta_dir'], 'split_result.yaml')

        chs = read_yaml_model(chs_fname, None)
        if chs:
            return chs
        if not self.args.split:
            return [md]

        lines = md.split('\n')
        lines_obj = [
            {'no': i, 'line': l[:50] + '...' if len(l) > 50 else l}
            for i, l in enumerate(lines)
        ]

        # Step1 正则信号
        signals = self.split_agent.extract_signals(lines_obj).signals
        logger.info(f'[6.1] 正则信号 {len(signals)} 条')

        # Step2 初步分章
        starts = self._parallel_initial_split(lines_obj, signals)
        if not starts:
            logger.warn('[6.2] 未识别到章节，全书作为一章')
            chs = [md]
            write_yaml_model(chs_fname, chs)
            return chs
        chapters = self._build_chapters_from_starts(starts, lines_obj, lines)
        logger.info(f'[6.2] 初步分章 {len(chapters)} 章')

        # Step3 编号众数
        modes = self.split_agent.estimate_number_modes(
            lines_obj, chapters, signals,
        )

        # Step4 规则定号
        seq = self.split_agent.fill_chapter_numbers(chapters, modes, signals)
        logger.info(
            f'[6.4] 最终 {len(seq.chapters)} 章，'
            f'合并 {sum(1 for d in seq.decisions if d.action == "merge_prev")} 次，'
            f'跳号 {sum(1 for d in seq.decisions if d.action == "gap")} 次'
        )

        # Step5 编号冲突复核
        reviews = self.split_agent.review_numbers(
            lines_obj, seq.chapters, seq.decisions, signals,
        )
        final_chapters = self.split_agent.apply_review_policy(
            seq.chapters, reviews, signals,
        )

        # Step6 标题修复（可选，默认 dry-run）
        repairs = []
        if getattr(self.args, 'repair', False):
            # 传完整文本而非截断的 lines_obj，否则补丁 old_text 与新文本
            # 对不上，_apply_repairs 会误判"原文已变"而跳过。
            lines_full = [{'no': i, 'line': l} for i, l in enumerate(lines)]
            repairs = self.split_agent.repair_titles(
                lines_full, final_chapters,
            ).patches
            logger.info(f'[6.6] 生成修复补丁 {len(repairs)} 条')
            if getattr(self.args, 'apply_repair', False):
                lines = self._apply_repairs(lines, repairs)
                logger.info('[6.6] 已应用修复补丁')

        # 切分
        chs = [
            '\n'.join(lines[ch.start_line: ch.end_line + 1])
            for ch in final_chapters
        ]

        # 落盘
        result = FinalChapterSplitResult(
            chapters=final_chapters,
            signals=signals,
            modes=modes,
            decisions=seq.decisions,
            reviews=reviews.reviews,
            repairs=repairs,
            diagnostics={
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
        )
        write_yaml_model(result_fname, result)
        write_yaml_model(chs_fname, chs)
        logger.info(f'[6] 完成，共 {len(chs)} 章')
        return chs

    # ── 主流程 ─────────────────────────────────────

    def run(self) -> None:
        if getattr(self.args, 'apply_repair', False) and \
           not getattr(self.args, 'repair', False):
            logger.warn('--apply-repair 需要配合 --repair，已自动关闭')
            self.args.apply_repair = False
        if not self.args.fname.endswith('.pdf'):
            logger.fatal('请提供PDF文件')
            return

        pj_dir = self.paths['pj_dir']
        md_fname = self.paths['md_fname']
        meta_dir = self.paths['meta_dir']

        os.makedirs(pj_dir, exist_ok=True)
        os.makedirs(meta_dir, exist_ok=True)
        if path.isfile(md_fname):
            logger.warn('PDF 已处理')
            return

        # 1. 加载 PDF
        doc, pdf_data, pdf_hash = self.load_pdf()
        # 2. 初始化 meta
        pages = self.init_page(doc)
        # 3. OCR 识别
        self.ocr_pages(doc, pdf_data, pages)
        # 4. 处理图片
        self.process_images(doc, pages, pdf_hash)
        # 5. 分组 + 后处理 + 翻译
        groups = self.group_pages(pages)
        # 6. 组间合并
        self.merge_groups(groups)
        # 7. 拼接全文
        full_text, name_cn = self.build_full_text(groups)
        # 8. 修正目录
        full_text = self.fix_toc(full_text)
        chs = self._split_chapters(md=full_text)
        # 9. 写入文件
        self.write_output_split(chs, name_cn) \
            if self.args.split else \
            self.write_output(chs, name_cn)
        del doc, pdf_data, pages, groups
        gc.collect()
        malloc_trim_linux()
        logger.info('[*] 处理完毕')
        


# ── 模块级工具函数 ────────────────────────────────


def mkgroups(pages: List[Page], args: argparse.Namespace) -> List[Group]:
    groups = [Group()]
    for p in pages:
        exi_len = sum(len(md) for md in groups[-1].raw)
        if exi_len > args.limit:
            groups.append(Group())
        groups[-1].raw.append(
            f"[PAGE {p.pgno}]\n\n{p.md}"
        )
    groups = [g for g in groups if g.raw]
    return groups


# ── 入口 ─────────────────────────────────────────


def pdf_ocr(args: argparse.Namespace) -> None:
    if args.debug:
        logger.setLevel(logging.DEBUG)
        oai_logger.setLevel(logging.DEBUG)
    if path.isfile(args.fname):
        fnames = [args.fname]
    else:
        fnames = [
            path.join(args.fname, f)
            for f in os.listdir(args.fname)
        ]
    fnames = [f for f in fnames if f.endswith('.pdf')]
    if not fnames:
        logger.fatal('请提供 PDF 或目录')
        return

    pool = ThreadPoolExecutor(args.file_threads)
    hdls = []
    for f in fnames:
        args = copy.deepcopy(args)
        args.fname = f
        args.func = None
        h = pool.submit(pdf_ocr_file_safe, args)
        hdls.append(h)
    for h in hdls:
        h.result()


def pdf_ocr_file_safe(args: argparse.Namespace) -> None:
    try:
        PDFOcrOrchestrator(args).run()
    except KeyboardInterrupt:
        raise
    except:
        logger.warn(traceback.format_exc())

def intersect_bbox(bbox1, bbox2):
    return (
        max(bbox1[0], bbox2[0]),
        max(bbox1[1], bbox2[1]),
        min(bbox1[2], bbox2[2]),
        min(bbox1[3], bbox2[3]),
    )

def norm_bbox(bbox):
    return (
        bbox[0],
        bbox[1],
        bbox[0] + bbox[2],
        bbox[1] + bbox[3],
    )

def is_scanned_page(page: PdfPage, text_threshold=20, image_coverage_threshold=0.8):
    """
    综合判断一个PDF页面是否为扫描件
    """
    # 1. 文本检查
    text = page.text
    if len(text) >= text_threshold:
        # 如果文本量足够，基本可以判定为非扫描件
        return False

    # 2. 图像覆盖检查
    page_bbox = norm_bbox(page.bbox)
    page_area = page.width * page.height
    total_image_area = 0

    # 获取页面中所有图片的列表
    image_list = page.images
    for img in image_list:
        # 获取该图片在页面上的显示区域
        bbox = norm_bbox(img['bbox'])
        # 计算当前图片与页面的交集面积
        intersection = intersect_bbox(page_bbox, bbox)
        w, h = intersection[2] - intersection[0], intersection[3] - intersection[2]
        total_image_area += w * h

    # 计算图像覆盖比例
    coverage_ratio = total_image_area / page_area if page_area > 0 else 0
    
    # 如果图像覆盖面积超过阈值，则判定为扫描件
    return coverage_ratio >= image_coverage_threshold


def reg_subparser(subparsers):
    pdf_ocr_parser = subparsers.add_parser("ocr", help="PDF OCR，生成可处理的文本/Markdown")
    pdf_ocr_parser.add_argument("fname", help="PDF 文件名")
    pdf_ocr_parser.add_argument("--dpi", type=int, default=150, help="DPI")
    pdf_ocr_parser.add_argument("--trans", action='store_true', help="是否翻译")
    pdf_ocr_parser.add_argument("--clean", action='store_true', help="是否清理标题")
    pdf_ocr_parser.add_argument("--split", action='store_true', help="是否划分章节")
    pdf_ocr_parser.add_argument("-sl", "--split-limit", type=int, default=3000, help="划分章节的分块大小上限")
    pdf_ocr_parser.add_argument("-so", "--split-overlap", type=int, default=50, help="划分章节的分块重叠大小")
    pdf_ocr_parser.add_argument("-md", "--mkdir", action='store_true', help="是否生成单个目录")
    pdf_ocr_parser.add_argument("-ft", "--file-threads", type=int, default=1, help="文件线程数")
    pdf_ocr_parser.add_argument("-pt", "--page-threads", type=int, default=8, help="页面线程数")
    pdf_ocr_parser.add_argument("-l", "--limit", type=int, default=8000, help="分组文本上限")
    pdf_ocr_parser.add_argument("-tt", "--text-thres", type=int, default=20, help="")
    pdf_ocr_parser.add_argument("-it", "--img-thres", type=float, default=0.8, help="")
    pdf_ocr_parser.add_argument("-fo", "--force-ocr", action='store_true', help="")
    pdf_ocr_parser.add_argument("--repair", action='store_true',
        help="生成章节标题修复补丁（dry-run）")
    pdf_ocr_parser.add_argument("--apply-repair", action='store_true',
        help="应用修复补丁，需配合 --repair")
    pdf_ocr_parser.set_defaults(func=pdf_ocr)
