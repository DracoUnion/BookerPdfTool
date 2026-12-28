"""六步分章流水线的规则层测试（不调用 LLM）。

对应任务书第 9 节验收标准的可执行部分，直接运行：
    python tests/test_resplit_rules.py
"""
import argparse
import sys
import types
from os import path

sys.path.insert(0, path.dirname(path.dirname(path.abspath(__file__))))

from BookerPdfTool.resplit_agent import ResplitAgent
from BookerPdfTool.resplit_models import *
from BookerPdfTool.util import gen_objs_md5


def mkargs(tmp):
    a = argparse.Namespace()
    a.dir = tmp
    a.oai_model = 'x'
    a.oai_key = 'x'
    a.oai_host = None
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
    a.split_limit = 3000
    a.split_overlap = 50
    a.page_threads = 2
    return a


def mklines(md):
    return [
        {'no': i, 'line': l[:50] + '...' if len(l) > 50 else l}
        for i, l in enumerate(md.split('\n'))
    ]


def build_agent(tmp):
    ag = ResplitAgent(mkargs(tmp))
    ag.llm = None  # 规则层不需要 LLM
    return ag


FAILS = []


def check(name, cond, extra=''):
    if cond:
        print(f'  PASS {name}')
    else:
        FAILS.append(name)
        print(f'  FAIL {name} {extra}')


def run_pipeline(ag, md, modes_override=None, reviews=None):
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    # 用 signals 直接构造 chapters（模拟 LLM 提名边界）
    starts = [s for s in signals if s.signal_type == 'chapter_cn']
    chapters = [
        InitialChapter(chapter_id=i, start_line=s.line_no, end_line=s.line_no,
                       title_line=s.line_no,
                       title_text=ag._line_text(lines_obj[s.line_no]))
        for i, s in enumerate(sorted(starts, key=lambda x: x.line_no))
    ]
    for i, ch in enumerate(chapters):
        ch.end_line = (chapters[i + 1].start_line - 1
                       if i + 1 < len(chapters) else len(lines_obj) - 1)
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    if modes_override is not None:
        modes = modes_override(chapters, modes)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    rv = reviews if reviews is not None else NumberReviewResult(reviews=[])
    final = ag.apply_review_policy(seq.chapters, rv, signals)
    return lines_obj, signals, chapters, modes, seq, final


def t_normal(tmp):
    print('[1] 正常书：第X章 + X.Y 节号')
    ag = build_agent(tmp)
    md = '\n'.join([
        '前言部分',
        '这是前言内容。',
        '',
        '第1章 绪论',
        '本章介绍绪论。',
        '1.1 背景',
        '背景内容。',
        '1.2 目标',
        '目标内容。',
        '',
        '第2章 方法',
        '本章介绍方法。',
        '2.1 数据',
        '数据内容。',
        '',
        '第3章 实验',
        '图 3-1 流程图',
        '3.1 设置',
        '设置内容。',
    ])
    _, _, _, modes, seq, final = run_pipeline(ag, md)
    nums = [c.final_number for c in final]
    check('章号 = [1,2,3]', nums == [1, 2, 3], nums)
    check('3 章', len(final) == 3, len(final))
    check('决策可追溯', all(d.source == 'rule' for d in seq.decisions))


def t_gap(tmp):
    print('[2] 缺第 2 章：保留跳号')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第1章 绪论',
        '内容。',
        '第3章 方法',
        '内容。',
    ])
    _, _, _, modes, seq, final = run_pipeline(ag, md)
    nums = [c.final_number for c in final]
    check('章号 = [1,3]', nums == [1, 3], nums)
    check('记录 gap', any(d.action == 'gap' for d in seq.decisions))
    check('不硬造第2章', 2 not in nums, nums)


def t_unstable_section(tmp):
    print('[3] 章内 x.y 的 x 不稳定：不误当章号')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第1章 绪论',
        '1.1 背景',
        '9.9 噪声节号',
        '8.8 噪声节号',
        '7.7 噪声节号',
    ])
    _, _, _, modes, seq, final = run_pipeline(ag, md)
    nums = [c.final_number for c in final]
    check('章号 = [1]', nums == [1], nums)
    check('mode_type = chapter', modes[0].mode_type == 'chapter',
          modes[0].mode_type)
    check('mode_number = 1', modes[0].mode_number == 1, modes[0].mode_number)


def t_no_numbers(tmp):
    print('[5] 全书无序号：首章 1，后续 +1，全部 inferred')
    ag = build_agent(tmp)
    md = '\n'.join([
        '绪论',
        '内容一。',
        '',
        '研究方法',
        '内容二。',
        '',
        '实验分析',
        '内容三。',
    ])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    chapters = [
        InitialChapter(chapter_id=i, start_line=n, end_line=n,
                       title_line=n, title_text=ag._line_text(lines_obj[n]))
        for i, n in enumerate([0, 3, 6])
    ]
    chapters[0].end_line, chapters[1].end_line = 2, 5
    chapters[2].end_line = len(lines_obj) - 1
    signals = [s for s in signals if s.signal_type != 'chapter_cn']
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    final = ag.apply_review_policy(seq.chapters, NumberReviewResult(), signals)
    nums = [c.final_number for c in final]
    check('章号 = [1,2,3]', nums == [1, 2, 3], nums)
    check('全部 inferred', all(c.inferred for c in final),
          [c.inferred for c in final])
    check('首章 infer_first', seq.decisions[0].action == 'infer_first')
    check('后续 infer_next',
          all(d.action == 'infer_next' for d in seq.decisions[1:]))


def t_duplicate(tmp):
    print('[6] 重复章号：合并')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第1章 绪论',
        '内容。',
        '第1章 又是绪论',
        '内容。',
        '第2章 方法',
        '内容。',
    ])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    chapters = [
        InitialChapter(chapter_id=i, start_line=s.line_no,
                       end_line=s.line_no, title_line=s.line_no,
                       title_text=s.raw)
        for i, s in enumerate(sorted(
            [s for s in signals if s.signal_type == 'chapter_cn'],
            key=lambda x: x.line_no))
    ]
    chapters[0].end_line = 3
    chapters[1].end_line = len(lines_obj) - 1
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    final = ag.apply_review_policy(seq.chapters, NumberReviewResult(), signals)
    nums = [c.final_number for c in final]
    check('合并为 2 章', len(final) == 2, len(final))
    check('章号无重复 = [1,2]', nums == [1, 2], nums)
    check('记录 merge_prev',
          any(d.action == 'merge_prev' for d in seq.decisions))
    check('合并扩 end_line', final[0].end_line == 3, final[0].end_line)


def t_volume_reset(tmp):
    print('[7] 递减章号但为部分重置：允许 volume_reset')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第1章 上篇绪论',
        '内容。',
        '第2章 上篇方法',
        '内容。',
        '',
        '第2部分 下篇',
        '',
        '第1章 下篇绪论',
        '内容。',
    ])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    check('识别 part 信号',
          any(s.signal_type == 'part' for s in signals))
    cn = sorted([s for s in signals if s.signal_type == 'chapter_cn'],
                key=lambda x: x.line_no)
    chapters = [
        InitialChapter(chapter_id=i, start_line=s.line_no,
                       end_line=s.line_no, title_line=s.line_no,
                       title_text=s.raw)
        for i, s in enumerate(cn)
    ]
    for i, ch in enumerate(chapters):
        ch.end_line = (chapters[i + 1].start_line - 1
                       if i + 1 < len(chapters) else len(lines_obj) - 1)
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    final = ag.apply_review_policy(seq.chapters, NumberReviewResult(), signals)
    actions = [d.action for d in seq.decisions]
    check('存在 volume_reset', 'volume_reset' in actions, actions)
    check('重置后章号 = 1',
          [c.final_number for c in final][-1] == 1,
          [c.final_number for c in final])


def t_decreasing_merge(tmp):
    print('[7b] 递减章号且无重置标记：合并')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第1章 绪论',
        '内容。',
        '第2章 方法',
        '内容。',
        '第1章 又绪论',
        '内容。',
    ])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    cn = sorted([s for s in signals if s.signal_type == 'chapter_cn'],
                key=lambda x: x.line_no)
    chapters = [
        InitialChapter(chapter_id=i, start_line=s.line_no,
                       end_line=s.line_no, title_line=s.line_no,
                       title_text=s.raw)
        for i, s in enumerate(cn)
    ]
    for i, ch in enumerate(chapters):
        ch.end_line = (chapters[i + 1].start_line - 1
                       if i + 1 < len(chapters) else len(lines_obj) - 1)
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    final = ag.apply_review_policy(seq.chapters, NumberReviewResult(), signals)
    actions = [d.action for d in seq.decisions]
    check('存在 merge_prev', 'merge_prev' in actions, actions)
    check('无 volume_reset', 'volume_reset' not in actions, actions)
    check('合并为 2 章', len(final) == 2, len(final))
    check('章号 = [1,2]', [c.final_number for c in final] == [1, 2],
          [c.final_number for c in final])


def t_low_conf_review(tmp):
    print('[5b] Step5 低置信保留规则结果')
    ag = build_agent(tmp)
    md = '\n'.join(['第1章 绪论', '内容。', '第2章 方法', '内容。'])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    chapters = [
        InitialChapter(chapter_id=i, start_line=s.line_no,
                       end_line=s.line_no, title_line=s.line_no,
                       title_text=s.raw)
        for i, s in enumerate(sorted(
            [s for s in signals if s.signal_type == 'chapter_cn'],
            key=lambda x: x.line_no))
    ]
    chapters[0].end_line = 1
    chapters[1].end_line = len(lines_obj) - 1
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    rv = NumberReviewResult(reviews=[NumberReview(
        chapter_id=1, line_no=chapters[1].start_line, current_number=2,
        issue_type='x', suggested_action='change_number',
        suggested_number=99, confidence=0.3, reason='low',
    )])
    final = ag.apply_review_policy(seq.chapters, rv, signals)
    check('低置信被忽略', [c.final_number for c in final] == [1, 2],
          [c.final_number for c in final])


def t_high_conf_review(tmp):
    print('[5c] Step5 高置信改号')
    ag = build_agent(tmp)
    md = '\n'.join(['第1章 绪论', '内容。', '第3章 方法', '内容。'])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    chapters = [
        InitialChapter(chapter_id=i, start_line=s.line_no,
                       end_line=s.line_no, title_line=s.line_no,
                       title_text=s.raw)
        for i, s in enumerate(sorted(
            [s for s in signals if s.signal_type == 'chapter_cn'],
            key=lambda x: x.line_no))
    ]
    chapters[0].end_line = 1
    chapters[1].end_line = len(lines_obj) - 1
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    seq = ag.fill_chapter_numbers(chapters, modes, signals)
    rv = NumberReviewResult(reviews=[NumberReview(
        chapter_id=1, line_no=chapters[1].start_line, current_number=3,
        issue_type='gap_but_same', suggested_action='change_number',
        suggested_number=2, confidence=0.95, reason='high',
    )])
    final = ag.apply_review_policy(seq.chapters, rv, signals)
    check('高置信改号为 2', [c.final_number for c in final] == [1, 2],
          [c.final_number for c in final])


def t_review_monotonic(tmp):
    print('[5d] Step5 破坏单调性的建议被拒')
    ag = build_agent(tmp)
    chapters = [
        InitialChapter(chapter_id=0, start_line=0, end_line=1,
                       title_line=0, final_number=1),
        InitialChapter(chapter_id=1, start_line=2, end_line=5,
                       title_line=2, final_number=2),
    ]
    rv = NumberReviewResult(reviews=[NumberReview(
        chapter_id=1, line_no=2, current_number=2,
        suggested_action='change_number', suggested_number=1,
        confidence=0.99, reason='x',
    )])
    final = ag.apply_review_policy(chapters, rv, [])
    check('单调性检查拒绝', [c.final_number for c in final] == [1, 2],
          [c.final_number for c in final])


def t_review_merge(tmp):
    print('[5e] Step5 高置信合并')
    ag = build_agent(tmp)
    chapters = [
        InitialChapter(chapter_id=0, start_line=0, end_line=1,
                       title_line=0, final_number=1),
        InitialChapter(chapter_id=1, start_line=2, end_line=5,
                       title_line=2, final_number=1),
    ]
    rv = NumberReviewResult(reviews=[NumberReview(
        chapter_id=1, line_no=2, current_number=1,
        suggested_action='merge_prev', confidence=0.9, reason='dup',
    )])
    final = ag.apply_review_policy(chapters, rv, [])
    check('合并为 1 章', len(final) == 1, len(final))
    check('end_line 扩展', final[0].end_line == 5, final[0].end_line)


def t_review_fabricated(tmp):
    print('[8] Step5 编造行号被丢弃')
    ag = build_agent(tmp)
    chapters = [
        InitialChapter(chapter_id=0, start_line=0, end_line=9,
                       title_line=0, final_number=1),
    ]
    rv = NumberReviewResult(reviews=[NumberReview(
        chapter_id=0, line_no=99999, current_number=1,
        suggested_action='change_number', suggested_number=7,
        confidence=0.99, reason='fabricated',
    )])
    final = ag.apply_review_policy(chapters, rv, [])
    check('编造行号不改章号', final[0].final_number == 1)


def t_repair(tmp):
    print('[10] Step6 dry-run 与补丁内容')
    ag = build_agent(tmp)
    md = '\n'.join([
        '前言',
        '前言内容。',
        '',
        '# 绪论',
        '内容。',
        '',
        '# 方法',
        '内容。',
    ])
    lines_obj = mklines(md)
    chapters = [
        InitialChapter(chapter_id=0, start_line=0, end_line=2,
                       title_line=0, title_text='前言', final_number=None),
        InitialChapter(chapter_id=1, start_line=3, end_line=5,
                       title_line=3, title_text='# 绪论', final_number=1),
        InitialChapter(chapter_id=2, start_line=6, end_line=7,
                       title_line=6, title_text='# 方法', final_number=2),
    ]
    res = ag.repair_titles(lines_obj, chapters)
    acts = {p.action: p for p in res.patches}
    check('生成 insert_number', 'insert_number' in acts,
          [p.action for p in res.patches])
    if 'insert_number' in acts:
        p = acts['insert_number']
        check('inferred=True', p.inferred)
        check('含 第N章 前缀', '第1章' in p.new_text or '第2章' in p.new_text,
              p.new_text)
    check('前言不加章号',
          all(p.line_no != 0 for p in res.patches),
          [p.line_no for p in res.patches])
    check('原 lines 未被修改',
          ag._line_text(lines_obj[3]) == '# 绪论')


def t_repair_apply(tmp):
    print('[10b] --apply-repair 才应用补丁')
    from BookerPdfTool.pdf_ocr import PDFOcrOrchestrator
    orch = PDFOcrOrchestrator.__new__(PDFOcrOrchestrator)
    lines = ['前言', '# 绪论', '# 方法']
    patches = [
        RepairPatch(line_no=1, action='insert_number',
                    old_text='# 绪论', new_text='# 第1章 绪论',
                    inferred=True, source='rule'),
        RepairPatch(line_no=99, action='insert_number',
                    old_text='x', new_text='y'),
        RepairPatch(line_no=0, action='insert_number',
                    old_text='stale', new_text='bad'),
    ]
    out = orch._apply_repairs(list(lines), patches)
    check('补丁已应用', out[1] == '# 第1章 绪论', out)
    check('越界补丁跳过', len(out) == 3, out)
    check('原文不匹配跳过', out[0] == '前言', out)


def t_signals(tmp):
    print('[S] Step1 信号提取')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第1章 绪论',
        '1.1 背景',
        '图 1-1 流程图',
        '学习目标',
        '小结',
        '- 列表项',
        '> 引文',
        '---',
        '第2部分 下篇',
        'Chapter 3 Methods',
    ])
    signals = ag.extract_signals(mklines(md)).signals
    types = {s.signal_type for s in signals}
    for t in ('chapter_cn', 'section_xy', 'figure_xy', 'semantic_start',
              'semantic_end', 'md_heading', 'noise', 'part'):
        check(f'有 {t} 信号', t in types, types)
    check('matched_number 保留原值',
          any(s.matched_number == '1' for s in signals
              if s.signal_type == 'chapter_cn'))


def t_line_access(tmp):
    print('[L] 行访问兼容 dict 与对象')
    ag = build_agent(tmp)
    check('dict no', ag._line_no({'no': 5}) == 5)
    check('dict text', ag._line_text({'text': 'a'}) == 'a')
    check('dict line', ag._line_text({'line': 'b'}) == 'b')
    check('obj no', ag._line_no(types.SimpleNamespace(no=7)) == 7)
    check('obj content',
          ag._line_text(types.SimpleNamespace(content='c')) == 'c')
    check('无字段返回 None/空',
          ag._line_no({'x': 1}) is None and ag._line_text({'x': 1}) == '')


def t_modes(tmp):
    print('[3b] Step3 分类型统计不混合')
    ag = build_agent(tmp)
    md = '\n'.join([
        '第7章 绪论',
        '1.1 背景',
        '2.2 其他',
        '3.3 其他',
    ])
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    chapters = [InitialChapter(chapter_id=0, start_line=0, end_line=3,
                               title_line=0, title_text='第7章 绪论')]
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    check('章级优先于节级', modes[0].mode_type == 'chapter',
          modes[0].mode_type)
    check('章号取 7', modes[0].mode_number == 7, modes[0].mode_number)
    check('mode_source=initial_chapter',
          modes[0].mode_source == 'initial_chapter', modes[0].mode_source)
    check('候选可追溯', len(modes[0].candidates) > 0)


def t_modes_none(tmp):
    print('[3c] Step3 无候选')
    ag = build_agent(tmp)
    md = '纯文本一行。\n another line.'
    lines_obj = mklines(md)
    signals = ag.extract_signals(lines_obj).signals
    chapters = [InitialChapter(chapter_id=0, start_line=0, end_line=1,
                               title_line=0, title_text='纯文本一行。')]
    modes = ag.estimate_number_modes(lines_obj, chapters, signals)
    check('mode_number=None', modes[0].mode_number is None)
    check('mode_source=none', modes[0].mode_source == 'none')


def t_build_chapters(tmp):
    print('[11] orchestrator 构造章节 + 去重')
    from BookerPdfTool.pdf_ocr import PDFOcrOrchestrator
    orch = PDFOcrOrchestrator.__new__(PDFOcrOrchestrator)
    lines = ['a', 'b', '第1章 c', 'd', '第2章 e', 'f']
    lines_obj = [{'no': i, 'line': l} for i, l in enumerate(lines)]
    starts = [
        JudgeSplitAccResult(no=4, confidence=0.9, final_reason='',
                            accepted_evidence=[], rejected_evidence=[],
                            need_human_review=False),
        JudgeSplitAccResult(no=2, confidence=0.8, final_reason='',
                            accepted_evidence=[], rejected_evidence=[],
                            need_human_review=False),
        JudgeSplitAccResult(no=999, confidence=0.99, final_reason='',
                            accepted_evidence=[], rejected_evidence=[],
                            need_human_review=False),
    ]
    chs = orch._build_chapters_from_starts(starts, lines_obj, lines)
    check('丢弃编造行号', len(chs) == 2, len(chs))
    check('首章吞并前置行', chs[0].start_line == 0, chs[0].start_line)
    check('title_line 保留提名行', chs[0].title_line == 2, chs[0].title_line)
    check('后续章按行号升序',
          [c.start_line for c in chs] == [0, 4], [c.start_line for c in chs])
    check('chapter_id 连续', [c.chapter_id for c in chs] == [0, 1])
    check('end_line 正确',
          [c.end_line for c in chs] == [3, 5], [c.end_line for c in chs])
    check('title_text 正确', chs[0].title_text == '第1章 c', chs[0].title_text)
    check('confidence 传递', chs[0].boundary_confidence == 0.8)


def t_split_no_chapter(tmp):
    print('[E] starts 为空 → 全书一章')
    from BookerPdfTool.pdf_ocr import PDFOcrOrchestrator
    orch = PDFOcrOrchestrator.__new__(PDFOcrOrchestrator)
    lines = ['a', 'b']
    lines_obj = [{'no': i, 'line': l} for i, l in enumerate(lines)]
    chs = orch._build_chapters_from_starts([], lines_obj, lines)
    check('返回空列表', chs == [], chs)


def t_cache_keys(tmp):
    print('[9] 缓存 key 版本与 signals 哈希')
    ag = build_agent(tmp)
    import os
    os.makedirs(ag.asset_dir, exist_ok=True)
    calls = []

    class FakeLLM:
        def ask_chatgpt_retry(self, ques, model, args, parse_output=None):
            calls.append(ques)
            if 'chapter_starts' in ques and 'reviews' not in ques:
                return ChapterSplitResult(chapter_starts=[
                    ChapterSplitLineResult(no=0, confidence=0.9, reason='r')])
            if 'reviews' in ques and 'counter_evidence' in ques:
                return CheckSplitResult(reviews=[])
            return JudgeSplitResult(chapter_starts=[
                JudgeSplitAccResult(no=0, confidence=0.9, final_reason='',
                                    accepted_evidence=[],
                                    rejected_evidence=[],
                                    need_human_review=False)],
                rejected_lines=[])
    ag.llm = FakeLLM()
    lines = [{'no': 0, 'line': '第1章 绪论'}]
    s1 = [SplitSignal(line_no=0, signal_type='chapter_cn', matched_number='1')]
    ag.split(lines, signals=s1)
    ag.check_split(lines, s1 and [ChapterSplitLineResult(
        no=0, confidence=0.9, reason='r')], signals=s1)
    ag.judge_split(lines, [ChapterSplitLineResult(
        no=0, confidence=0.9, reason='r')], CheckSplitResult(reviews=[]),
        signals=s1)
    names = sorted(os.listdir(ag.asset_dir))
    check('chspl_v2 存在', any(n.startswith('chspl_v2_') for n in names), names)
    check('chk_spl_v2 存在',
          any(n.startswith('chk_spl_v2_') for n in names), names)
    check('jdg_spl_v2 存在',
          any(n.startswith('jdg_spl_v2_') for n in names), names)
    check('prompt 含 signals 区块',
          all('正则参考信号' in q for q in calls), len(calls))
    check('prompt 含行号说明',
          all('必须是输入行号' in q for q in calls))
    # 缓存命中
    n_before = len(calls)
    ag.split(lines, signals=s1)
    check('缓存命中不重复调用', len(calls) == n_before,
          (n_before, len(calls)))
    # signals 变化 → 缓存失效
    s2 = [SplitSignal(line_no=0, signal_type='chapter_cn', matched_number='2')]
    ag.split(lines, signals=s2)
    check('signals 变化使缓存失效', len(calls) == n_before + 1,
          (n_before, len(calls)))


def t_num_review_pmt(tmp):
    print('[P] CH_NUM_REVIEW_PMT 区块齐全')
    from BookerPdfTool.resplit_pmt import CH_NUM_REVIEW_PMT
    for k in ('{text}', '{chapters}', '{decisions}', '{signals}'):
        check(f'含 {k}', k in CH_NUM_REVIEW_PMT)
    for a in ('keep', 'merge_prev', 'mark_gap', 'volume_reset',
              'change_number', 'need_human_review'):
        check(f'含动作 {a}', a in CH_NUM_REVIEW_PMT)


def main():
    import tempfile
    tmp = tempfile.mkdtemp()
    for fn in [
        t_signals, t_line_access, t_modes, t_modes_none, t_normal, t_gap,
        t_unstable_section, t_no_numbers, t_duplicate, t_volume_reset,
        t_decreasing_merge,
        t_low_conf_review, t_high_conf_review, t_review_monotonic,
        t_review_merge, t_review_fabricated, t_repair, t_repair_apply,
        t_build_chapters, t_split_no_chapter, t_cache_keys, t_num_review_pmt,
    ]:
        try:
            fn(tmp)
        except Exception as e:
            import traceback
            traceback.print_exc()
            FAILS.append(f'{fn.__name__}: {e}')
    print()
    if FAILS:
        print(f'{len(FAILS)} FAILURES:')
        for f in FAILS:
            print(' -', f)
        sys.exit(1)
    print('ALL PASS')


if __name__ == '__main__':
    main()