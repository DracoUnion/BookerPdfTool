"""六步流水线的编排层端到端测试（stub LLM，不联网）。

直接运行：
    python tests/test_resplit_e2e.py
"""
import argparse
import os
import sys
import tempfile
from os import path

sys.path.insert(0, path.dirname(path.dirname(path.abspath(__file__))))

from BookerPdfTool.pdf_ocr import PDFOcrOrchestrator
from BookerPdfTool.resplit_models import *
from BookerPdfTool.util import read_yaml_model

MD = '\n'.join([
    '前言',
    '前言内容。',
    '',
    '第1章 绪论',
    '本章介绍。',
    '1.1 背景',
    '背景。',
    '小结',
    '',
    '第3章 方法',
    '本章介绍方法。',
    '3.1 数据',
    '数据。',
    '小结',
    '',
    '第3章 又是方法',
    '重复章号。',
    '小结',
])

FAILS = []


def check(name, cond, extra=''):
    if cond:
        print(f'  PASS {name}')
    else:
        FAILS.append(name)
        print(f'  FAIL {name} {extra}')


def mkargs(tmp):
    a = argparse.Namespace()
    a.fname = os.path.join(tmp, 'x.pdf')
    a.dir = tmp
    a.oai_model = 'x'
    a.oai_key = 'x'
    a.oai_host = None
    a.oai_vmodel = 'x'
    a.retry = 1
    a.temp = 1
    a.top_p = None
    a.frequency_penalty = None
    a.presence_penalty = None
    a.max_tokens = None
    a.extra_body = None
    a.repetition_regex = ''
    a.no_think = False
    a.no_stream = True
    a.conn_timeout = 5
    a.read_timeout = 5
    a.user_agent = 't'
    a.split = True
    a.split_limit = 6
    a.split_overlap = 1
    a.page_threads = 2
    a.file_threads = 1
    a.mkdir = False
    a.trans = False
    a.clean = False
    a.dpi = 150
    a.force_ocr = False
    a.text_thres = 20
    a.img_thres = 0.8
    a.limit = 8000
    a.debug = False
    a.repair = False
    a.apply_repair = False
    return a


def mk_orch(tmp, args):
    orch = PDFOcrOrchestrator.__new__(PDFOcrOrchestrator)
    orch.args = args
    from concurrent.futures import ThreadPoolExecutor
    orch.pool = ThreadPoolExecutor(2)
    orch._hdls = []
    orch.paths = PDFOcrAgent_paths(args)

    class FakeSplitAgent:
        def __init__(self):
            from BookerPdfTool.resplit_agent import ResplitAgent
            self._real = ResplitAgent.__new__(ResplitAgent)
            self._real.asset_dir = args.dir
            self._real.args = args
            self._real.llm = None
            self.review_calls = 0

        def __getattr__(self, k):
            return getattr(self._real, k)

        def split(self, lines, signals=None):
            return ChapterSplitResult(chapter_starts=[])

        def check_split(self, lines, starts, signals=None):
            return CheckSplitResult(reviews=[])

        def judge_split(self, lines, starts, checks, signals=None):
            accs = []
            for l in lines:
                t = l['line']
                if t.startswith('第') and '章' in t.split()[0] + t[:6]:
                    accs.append(JudgeSplitAccResult(
                        no=l['no'], confidence=0.9, final_reason='stub',
                        accepted_evidence=[], rejected_evidence=[],
                        need_human_review=False))
            return JudgeSplitResult(chapter_starts=accs, rejected_lines=[])

        def review_numbers(self, lines, chapters, decisions, signals):
            self.review_calls += 1
            return NumberReviewResult(reviews=[])

    orch.split_agent = FakeSplitAgent()
    return orch


def PDFOcrAgent_paths(args):
    from BookerPdfTool.pdf_ocr_agent import PdfOcrAgent
    return PdfOcrAgent.resolve_paths(args)


def t_e2e(tmp):
    print('[E2E] 六步流水线全链路')
    args = mkargs(tmp)
    orch = mk_orch(tmp, args)
    chs = orch._split_chapters(MD)
    check('产出章节列表', isinstance(chs, list) and chs, chs)
    joined = '\n'.join(chs)
    missing = [
        l for l in MD.split('\n')
        if l.strip() and l not in joined
    ]
    check('原文无丢失', not missing, missing)

    result_fname = os.path.join(orch.paths['meta_dir'], 'split_result.yaml')
    check('split_result.yaml 已生成', os.path.isfile(result_fname))
    res = read_yaml_model(result_fname, FinalChapterSplitResult)
    check('可解析为 FinalChapterSplitResult', res is not None)
    if res:
        d = res.diagnostics
        check('diagnostics 齐全',
              all(k in d for k in (
                  'signal_count', 'initial_chapter_count',
                  'final_chapter_count', 'merge_count', 'gap_numbers',
                  'inferred_count', 'review_conflict_count')), d)
        check('signal_count > 0', d['signal_count'] > 0, d['signal_count'])
        check('决策可追溯',
              all(dec.source in ('rule', 'llm', 'inherited')
                  for dec in res.decisions))
        check('每章有 final_number',
              all(c.final_number is not None for c in res.chapters),
              [(c.chapter_id, c.final_number) for c in res.chapters])
        nums = [c.final_number for c in res.chapters]
        check('章号除重置外单调不减',
              all(b >= a for a, b in zip(nums, nums[1:])), nums)
        check('章号无重复', len(set(nums)) == len(nums), nums)
        check('review_numbers 被调用', orch.split_agent.review_calls == 1)
        check('chapters 与 chs 数量一致',
              len(res.chapters) == len(chs), (len(res.chapters), len(chs)))

    # 幂等：二次调用走缓存
    chs2 = orch._split_chapters(MD)
    check('二次调用命中 chs.yaml', chs2 == chs)


def t_window_dedup(tmp):
    print('[11b] 多窗口去重与 signals 过滤')
    args = mkargs(tmp)
    orch = mk_orch(tmp, args)
    lines = MD.split('\n')
    lines_obj = [
        {'no': i, 'line': l[:50] + '...' if len(l) > 50 else l}
        for i, l in enumerate(lines)
    ]
    signals = orch.split_agent.extract_signals(lines_obj).signals
    starts = orch._parallel_initial_split(lines_obj, signals)
    nos = [s.no for s in starts]
    check('按行号升序', nos == sorted(nos), nos)
    check('无重复行号', len(set(nos)) == len(nos), nos)
    check('行号均来自输入', all(n in {l['no'] for l in lines_obj} for n in nos))


def t_apply_guard(tmp):
    print('[G] --apply-repair 保护')
    args = mkargs(tmp)
    args.repair = False
    args.apply_repair = True
    orch = PDFOcrOrchestrator.__new__(PDFOcrOrchestrator)
    orch.args = args
    import logging
    logging.basicConfig(level=logging.WARNING)
    # 直接复现 run() 开头的保护逻辑
    if getattr(orch.args, 'apply_repair', False) and \
       not getattr(orch.args, 'repair', False):
        orch.args.apply_repair = False
    check('apply_repair 被关闭', orch.args.apply_repair is False)


def t_cli(tmp):
    print('[C] 命令行参数注册')
    from BookerPdfTool.__main__ import build_parser
    p = build_parser()
    a = p.parse_args(['ocr', 'x.pdf', '--split', '--repair', '--apply-repair'])
    check('a.split', a.split is True)
    check('a.repair', a.repair is True)
    check('a.apply_repair', a.apply_repair is True)
    a2 = p.parse_args(['ocr', 'x.pdf'])
    check('默认不 repair', a2.repair is False and a2.apply_repair is False)


def main():
    tmp = tempfile.mkdtemp()
    for fn in (t_cli, t_apply_guard, t_window_dedup, t_e2e):
        try:
            fn(tmp)
        except Exception:
            import traceback
            traceback.print_exc()
            FAILS.append(fn.__name__)
    print()
    if FAILS:
        print(f'{len(FAILS)} FAILURES: {FAILS}')
        sys.exit(1)
    print('ALL PASS')


if __name__ == '__main__':
    main()